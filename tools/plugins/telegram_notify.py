"""HARVIS Tool Plugin: send_telegram

Allows HARVIS to send direct Telegram messages, photos, audio, voice notes, and
files/media to the user's phone/Telegram app reliably with per-chat pacing,
429 FloodWait retries, and sendPhoto -> sendDocument fallback.
"""

from __future__ import annotations

import os
import sys
import threading
import time

import requests

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from config import TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USERS
except ImportError:
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM")
    TELEGRAM_ALLOWED_USERS = []

from db.store import get_active_session, save_message

_MAX_BOT_FILE_BYTES = 50 * 1024 * 1024
_PACE_GAP_SEC = 1.1
_CHAT_LOCK = threading.Lock()
_CHAT_NEXT_TS: dict[int, float] = {}

PLUGIN_SCHEMA = {
    "name": "send_telegram",
    "description": (
        "Send direct Telegram messages, media, photos, audio/mp3, voice notes, or files/documents "
        "(single `file_path` or a `file_paths` list) to the user's Telegram chat with rate-limit retry."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "message": {
                "type": "string",
                "description": "Text message or caption to accompany the file/media (optional if file_path or file_paths is provided).",
            },
            "file_path": {
                "type": "string",
                "description": "Path to a single local file, photo, screenshot, audio, or document to send.",
            },
            "file_paths": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Optional list of multiple local file paths to send sequentially with rate-limit pacing.",
            },
            "media_type": {
                "type": "string",
                "enum": ["auto", "photo", "audio", "voice", "document"],
                "description": "Type of media ('photo', 'audio', 'voice', 'document', or 'auto' to infer from extension).",
            },
        },
        "required": [],
    },
}


def _detect_media_type(file_path: str, requested: str = "auto") -> str:
    if requested and requested != "auto":
        return requested
    ext = os.path.splitext(file_path)[1].lower()
    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"):
        return "photo"
    if ext in (".mp3", ".m4a", ".flac", ".wav", ".aac"):
        return "audio"
    if ext in (".ogg", ".oga", ".opus"):
        return "voice"
    return "document"


def _target_chat_ids() -> list[int]:
    env_chat = os.getenv("HARVIS_TELEGRAM_CHAT", "").strip()
    if env_chat:
        try:
            return [int(env_chat)]
        except ValueError:
            pass
    return list(TELEGRAM_ALLOWED_USERS or [])


def _tg_post(chat_id: int, url: str, *, json_payload=None, form_data=None, file_path: str | None = None,
             field_name: str | None = None, timeout: float = 45.0) -> tuple[bool, str]:
    """Rate-paced Telegram Bot API POST with 429 RetryAfter & transient error retry."""
    data = dict(form_data or {})
    with _CHAT_LOCK:
        for attempt in range(7):
            now = time.monotonic()
            wait = _CHAT_NEXT_TS.get(chat_id, 0.0) - now
            if wait > 0:
                time.sleep(wait)
            try:
                if file_path and field_name:
                    with open(file_path, "rb") as fh:
                        resp = requests.post(url, data=data, files={field_name: fh}, timeout=timeout)
                else:
                    resp = requests.post(url, json=json_payload, timeout=timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                delay = min(2 ** attempt, 16)
                _CHAT_NEXT_TS[chat_id] = time.monotonic() + delay
                if attempt == 6:
                    return False, str(exc)
                continue
            except Exception as exc:  # noqa: BLE001
                return False, str(exc)

            _CHAT_NEXT_TS[chat_id] = time.monotonic() + _PACE_GAP_SEC
            if resp.status_code == 200:
                return True, ""

            desc = ""
            retry_after = None
            try:
                obj = resp.json()
                desc = str(obj.get("description") or "")
                retry_after = (obj.get("parameters") or {}).get("retry_after")
            except Exception:
                desc = (resp.text or "")[:240]

            if resp.status_code == 429:
                try:
                    delay = max(1.0, float(retry_after or 2)) + 0.5
                except Exception:
                    delay = 2.5
                _CHAT_NEXT_TS[chat_id] = time.monotonic() + delay
                if attempt < 6:
                    continue
                return False, f"HTTP 429: {desc}"

            if resp.status_code == 400:
                if json_payload and "parse_mode" in json_payload:
                    json_payload = dict(json_payload)
                    json_payload.pop("parse_mode", None)
                    continue
                if form_data and "parse_mode" in data:
                    data.pop("parse_mode", None)
                    continue
                return False, f"HTTP 400: {desc}"

            if resp.status_code >= 500 and attempt < 6:
                _CHAT_NEXT_TS[chat_id] = time.monotonic() + min(2 ** attempt, 10)
                continue
            return False, f"HTTP {resp.status_code}: {desc}"

    return False, "Telegram API retries exhausted"


def _send_one_file(base_url: str, cid: int, target_sid: str, path: str, caption: str, media_type: str) -> tuple[bool, str]:
    size = os.path.getsize(path)
    if size <= 0:
        return False, f"File is empty (0 bytes): {path}"
    if size > _MAX_BOT_FILE_BYTES:
        mb = size / (1024 * 1024)
        return False, f"File exceeds Telegram 50 MB limit ({mb:.1f} MB): {path}"

    mtype = _detect_media_type(path, media_type)
    endpoint_map = {
        "photo": ("sendPhoto", "photo"),
        "audio": ("sendAudio", "audio"),
        "voice": ("sendVoice", "voice"),
        "document": ("sendDocument", "document"),
    }
    endpoint, field_name = endpoint_map.get(mtype, ("sendDocument", "document"))
    form = {"chat_id": cid}
    if caption:
        form["caption"] = caption[:1000]

    ok, err = _tg_post(
        cid,
        f"{base_url}/{endpoint}",
        form_data=form,
        file_path=path,
        field_name=field_name,
        timeout=60.0,
    )
    if not ok and mtype == "photo":
        # Photos >10 MB or odd dimensions fall back automatically to sendDocument.
        ok, doc_err = _tg_post(
            cid,
            f"{base_url}/sendDocument",
            form_data=form,
            file_path=path,
            field_name="document",
            timeout=60.0,
        )
        if ok:
            mtype = "document"
        else:
            err = f"photo: {err}; document fallback: {doc_err}"
    if ok:
        save_message(target_sid, "assistant", f"[Sent {mtype}: {os.path.basename(path)}] {caption}".strip())
    return ok, err


def handler(args):
    token = TELEGRAM_BOT_TOKEN or os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM")
    if not token:
        return {"success": False, "error": "TELEGRAM_BOT_TOKEN is not configured in .env."}

    text = ""
    file_path = None
    file_paths = []
    media_type = "auto"

    if isinstance(args, dict):
        text = str(args.get("message") or "")
        file_path = args.get("file_path")
        raw_paths = args.get("file_paths") or []
        if isinstance(raw_paths, list):
            file_paths = [str(p) for p in raw_paths if str(p).strip()]
        media_type = str(args.get("media_type") or "auto")
    else:
        text = str(args)

    paths: list[str] = []
    if file_path and str(file_path).strip():
        paths.append(os.path.expanduser(str(file_path).strip()))
    for p in file_paths:
        ep = os.path.expanduser(p.strip())
        if ep and ep not in paths:
            paths.append(ep)

    for p in paths:
        if not os.path.exists(p):
            return {"success": False, "error": f"File not found: {p}"}

    if not text and not paths:
        return {"success": False, "error": "Either 'message', 'file_path', or 'file_paths' must be provided."}

    chat_ids = _target_chat_ids()
    if not chat_ids:
        return {"success": False, "error": "TELEGRAM_ALLOWED_USERS is not configured in .env."}

    base_url = f"https://api.telegram.org/bot{token}"
    sent_count = 0
    errors: list[str] = []

    for cid in chat_ids:
        active_sid = get_active_session(cid)
        target_sid = f"telegram_{cid}_{active_sid}" if (active_sid and active_sid != "general") else f"telegram_{cid}"
        if not paths:
            ok, err = _tg_post(
                cid,
                f"{base_url}/sendMessage",
                json_payload={"chat_id": cid, "text": text[:4096], "parse_mode": "Markdown"},
                timeout=15.0,
            )
            if ok:
                sent_count += 1
                save_message(target_sid, "assistant", text)
            elif err:
                errors.append(err)
        else:
            total = len(paths)
            for i, p in enumerate(paths):
                cap = text if (total == 1 or not text) else (f"{text} ({i + 1}/{total})" if i == 0 else f"{i + 1}/{total}")
                ok, err = _send_one_file(base_url, cid, target_sid, p, cap, media_type)
                if ok:
                    sent_count += 1
                elif err:
                    errors.append(f"{os.path.basename(p)}: {err}")

    if sent_count > 0 and not errors:
        desc = f"{len(paths)} file(s)" if len(paths) > 1 else (f"file '{paths[0]}'" if paths else f"message '{text}'")
        return {"success": True, "output": f"Telegram dispatch succeeded for {desc}."}
    if sent_count > 0 and errors:
        return {
            "success": True,
            "output": f"Sent {sent_count} item(s) with {len(errors)} error(s): {'; '.join(errors[:5])}",
        }
    return {"success": False, "error": "; ".join(errors[:5]) or "Failed to send Telegram message/media."}
