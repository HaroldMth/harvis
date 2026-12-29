"""Attachment registry + action dispatch for HARVIS.

A single attachment record is shared by all four surfaces (Workspace Web UI,
TUI, Telegram, mobile) and by the ``harvis_send_attachment`` MCP tool. Records
live under ``~/.harvis/attachments/<id>.json``; an append-only ``history.jsonl``
keeps a timeline for the Workspace UI.

Security: every path goes through :func:`is_secret_path`; secret stores
(``~/.tokens``, ``~/.ssh``, private keys, browser profiles, ...) are denied on
*every* read, before any byte is opened.
"""

from __future__ import annotations

import json
import logging
import mimetypes
import os
import re
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

LOG = logging.getLogger("harvis.attachments")

HARVIS_DIR = Path.home() / ".harvis"
ATTACHMENTS_DIR = HARVIS_DIR / "attachments"
HISTORY_FILE = ATTACHMENTS_DIR / "history.jsonl"
PENDING_FILE = ATTACHMENTS_DIR / "pending.jsonl"
MAX_BUTTONS = 2

KINDS = (
    "markdown", "image", "html", "diff", "log", "config", "table",
    "code", "audio", "video", "diagram", "pdf", "archive", "sqlite", "fallback",
)

_EXT_KIND = {
    "md": "markdown", "markdown": "markdown", "mdx": "markdown",
    "png": "image", "jpg": "image", "jpeg": "image", "webp": "image", "gif": "image",
    "html": "html", "htm": "html",
    "diff": "diff", "patch": "diff",
    "log": "log",
    "json": "config", "jsonc": "config", "yaml": "config", "yml": "config", "toml": "config",
    "csv": "table", "tsv": "table",
    "py": "code", "ts": "code", "tsx": "code", "js": "code", "jsx": "code", "sh": "code",
    "bash": "code", "dart": "code", "rs": "code", "go": "code", "c": "code", "cpp": "code",
    "h": "code", "hpp": "code", "java": "code", "rb": "code", "php": "code", "lua": "code",
    "kt": "code", "swift": "code", "sql": "code", "css": "code", "scss": "code", "yml2": "config",
    "ogg": "audio", "mp3": "audio", "wav": "audio", "m4a": "audio", "flac": "audio",
    "mp4": "video", "webm": "video", "mov": "video", "mkv": "video",
    "svg": "diagram", "mmd": "diagram",
    "pdf": "pdf",
    "zip": "archive", "jar": "archive", "tar": "archive", "gz": "archive",
    "tgz": "archive", "7z": "archive",
    "db": "sqlite", "sqlite": "sqlite", "sqlite3": "sqlite", "db3": "sqlite",
}

_SECRET_NAMES = {"tokens", "companion.json", "credentials", "credentials.json", ".netrc", ".pgpass"}
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".kdbx", ".env")
_SECRET_PREFIXES = (
    Path.home() / ".ssh", Path.home() / ".gnupg", Path.home() / ".tokens",
    Path.home() / ".harvis" / "companion.json",
    Path.home() / ".config" / "google-chrome", Path.home() / ".mozilla",
    Path.home() / ".config" / "chromium",
)


class AttachmentError(RuntimeError):
    pass


def is_secret_path(path: str | Path) -> bool:
    """True when the path is a secret store or private key material."""
    try:
        p = Path(path).expanduser().resolve()
    except Exception:
        return True
    for prefix in _SECRET_PREFIXES:
        try:
            p.relative_to(prefix.resolve())
            return True
        except ValueError:
            continue
    posix = p.as_posix()
    for marker in ("/.config/google-chrome", "/.config/chromium", "/.mozilla", "/.config/brave"):
        if marker in posix:
            return True
    name = p.name.lower()
    if name in _SECRET_NAMES or name in {"login data", "cookies", "web data"}:
        return True
    if name.startswith("id_rsa") or name.startswith("id_ed25519"):
        return True
    if any(name.endswith(suf) for suf in _SECRET_SUFFIXES):
        return True
    if name == ".env" or name.startswith(".env."):
        return True
    return False


def assert_readable(path: str | Path) -> Path:
    """Resolve a path and refuse secrets. Raises AttachmentError on denial."""
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = Path.home() / p
    try:
        p = p.resolve()
    except Exception as exc:
        raise AttachmentError(f"invalid path: {exc}") from exc
    if is_secret_path(p):
        raise AttachmentError("refused: this path is a protected secret store")
    if not p.exists():
        raise AttachmentError("file not found")
    if not p.is_file():
        raise AttachmentError("not a regular file")
    return p


def detect_kind(path: str | Path, kind: str = "auto", mime: str = "") -> str:
    kind = (kind or "auto").strip().lower()
    if kind in KINDS:
        return kind
    suffix = Path(path).suffix.lower().lstrip(".")
    if suffix in _EXT_KIND:
        k = _EXT_KIND[suffix]
        if suffix == "gif":
            try:
                if Path(path).stat().st_size > 2 * 1024 * 1024:
                    return "video"
            except OSError:
                pass
        return k
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    if mime == "application/pdf":
        return "pdf"
    return "fallback"


def _mime_for(path: Path, kind: str) -> str:
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        return guessed
    return {
        "markdown": "text/markdown", "diff": "text/x-diff", "table": "text/csv",
        "config": "application/json", "code": "text/x-code", "html": "text/html",
        "archive": "application/zip", "sqlite": "application/vnd.sqlite3",
    }.get(kind, "application/octet-stream")


def validate_buttons(buttons) -> list[dict]:
    if not buttons:
        return []
    if not isinstance(buttons, list):
        raise AttachmentError("buttons must be a list")
    if len(buttons) > MAX_BUTTONS:
        raise AttachmentError(f"at most {MAX_BUTTONS} buttons are allowed")
    out = []
    for b in buttons:
        if not isinstance(b, dict):
            raise AttachmentError("each button must be an object")
        label = str(b.get("label", "")).strip()
        prompt = str(b.get("prompt", "")).strip()
        if not label or not prompt:
            raise AttachmentError("each button needs label and prompt")
        style = str(b.get("style", "secondary")).strip().lower()
        if style not in ("primary", "secondary"):
            style = "secondary"
        out.append({
            "label": label[:80], "prompt": prompt[:4000], "style": style,
            "confirm": bool(b.get("confirm", False)),
        })
    return out


_lock = threading.Lock()


def _ensure() -> None:
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)


def _record_path(att_id: str) -> Path:
    if not re.fullmatch(r"att_[a-f0-9]{12}", att_id or ""):
        raise AttachmentError("invalid attachment id")
    return ATTACHMENTS_DIR / f"{att_id}.json"


_surface_sink = None


def set_surface_sink(fn) -> None:
    """Register a callback that pushes a new attachment card to a live surface."""
    global _surface_sink
    _surface_sink = fn


def create_attachment(
    file_path: str,
    *,
    title: str = "",
    summary: str = "",
    kind: str = "auto",
    buttons=None,
    origin: dict | None = None,
) -> dict:
    p = assert_readable(file_path)
    _ensure()
    mime = _mime_for(p, detect_kind(p, kind, ""))
    resolved_kind = detect_kind(p, kind, mime)
    att_id = f"att_{uuid.uuid4().hex[:12]}"
    record = {
        "id": att_id,
        "file_path": str(p),
        "title": (title or p.name)[:200],
        "summary": summary[:500],
        "kind": resolved_kind,
        "mime": mime,
        "size": p.stat().st_size,
        "buttons": validate_buttons(buttons),
        "created": time.time(),
        "origin": origin or {"surface": "unknown", "session": ""},
    }
    with _lock:
        _record_path(att_id).write_text(json.dumps(record, indent=2), encoding="utf-8")
        with HISTORY_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "attachment", **record}) + "\n")
    sink = _surface_sink
    if sink is not None and (record.get("origin") or {}).get("surface") == "telegram":
        try:
            sink(record)
        except Exception as exc:  # noqa: BLE001
            LOG.warning("surface sink failed: %s", exc)
    return record


def get_attachment(att_id: str) -> dict:
    path = _record_path(att_id)
    if not path.exists():
        raise AttachmentError("attachment not found")
    return json.loads(path.read_text(encoding="utf-8"))


def list_attachments(limit: int = 50) -> list[dict]:
    _ensure()
    files = sorted(ATTACHMENTS_DIR.glob("att_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files[: max(1, min(500, limit))]:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            continue
    return out


def find_attachment(file_path: str = "", title: str = "", limit: int = 200) -> dict | None:
    """Find the most recent persisted attachment record matching file_path and/or title."""
    fp = os.path.expanduser(str(file_path or "").strip())
    ttl = str(title or "").strip()
    if not fp and not ttl:
        return None
    records = list_attachments(limit=limit)
    if fp and ttl:
        for r in records:
            if r.get("file_path") == fp and r.get("title") == ttl:
                return r
    if fp:
        for r in records:
            if r.get("file_path") == fp:
                return r
    if ttl:
        for r in records:
            if r.get("title") == ttl:
                return r
    return None


def raw_url(att_id: str) -> str:
    return f"/companion/attachments/{quote(att_id)}/raw"


def _history_append(entry: dict) -> None:
    _ensure()
    with HISTORY_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def record_action_log(att_id: str, label: str) -> None:
    _history_append({"event": "action", "id": att_id, "log": f"\u25b6 Action: {label}", "ts": time.time()})


def _queue_pending(att_id: str, prompt: str, origin: dict) -> None:
    _ensure()
    entry = {"id": att_id, "prompt": prompt, "origin": origin, "ts": time.time()}
    with PENDING_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _dispatch_to_opencode(prompt: str, session: str) -> bool:
    """Best-effort: hand the prompt to the OpenCode TUI HTTP API if reachable."""
    import urllib.request

    for port in (18791, 49374):
        try:
            url = f"http://127.0.0.1:{port}/session/{quote(session or 'default')}/message"
            body = json.dumps({"parts": [{"type": "text", "text": prompt}]}).encode()
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=2) as resp:  # noqa: S310
                if resp.status < 300:
                    return True
        except Exception:
            continue
    return False


def dispatch_action(att_id: str, index: int, confirm: bool = False, skip_dispatch: bool = False) -> dict:
    """Log ``▶ Action: <label>`` and feed the button prompt to the origin session."""
    record = get_attachment(att_id)
    buttons = record.get("buttons") or []
    try:
        idx = int(index)
    except (TypeError, ValueError):
        raise AttachmentError("index must be an integer")
    if idx < 0 or idx >= len(buttons):
        raise AttachmentError("button index out of range")
    button = buttons[idx]
    if button.get("confirm") and not confirm:
        return {"ok": False, "needs_confirm": True, "label": button["label"]}

    label = button["label"]
    prompt = button["prompt"]
    record_action_log(att_id, label)
    _history_append({"event": "action_prompt", "id": att_id, "prompt": prompt, "ts": time.time()})

    origin = record.get("origin") or {}
    surface = origin.get("surface", "")
    session = str(origin.get("session", "") or "")
    dispatched = False

    if not skip_dispatch:
        if surface == "telegram":
            dispatched = _dispatch_telegram(prompt, origin)
        else:
            dispatched = _dispatch_to_opencode(prompt, session)
    if not dispatched and not skip_dispatch:
        _queue_pending(att_id, prompt, origin)

    return {
        "ok": True,
        "log": f"\u25b6 Action: {label}",
        "prompt": prompt,
        "index": idx,
        "dispatched": dispatched,
        "queued": not dispatched,
    }


def _dispatch_telegram(prompt: str, origin: dict) -> bool:
    """Run the prompt through telegram_bot.submit_query in a worker thread."""
    chat_id = origin.get("chat_id")
    if chat_id is None:
        return False
    try:
        import asyncio

        from telegram_bot import bot as tg

        async def run():
            update = tg._SyntheticUpdate(chat_id) if hasattr(tg, "_SyntheticUpdate") else None
            if update is None:
                return False
            await tg.submit_query(update, None, prompt)
            return True

        return bool(asyncio.run(run()))
    except Exception as exc:  # noqa: BLE001
        LOG.warning("telegram dispatch failed: %s", exc)
        return False
