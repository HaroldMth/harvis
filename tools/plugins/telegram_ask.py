"""HARVIS Tool Plugin: ask_telegram

Send an interactive question to Harold on Telegram with any number of inline
buttons plus optional free-text custom responses, and wait for his reply.
"""

from __future__ import annotations

import html as _html
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

import requests

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

try:
    from config import TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USERS
except ImportError:
    TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM")
    TELEGRAM_ALLOWED_USERS = []

PLUGIN_SCHEMA = {
    "name": "ask_telegram",
    "description": (
        "Ask the user a question on Telegram with as many clickable inline buttons as needed "
        "plus optional custom free-text reply, and wait until the user taps a button or replies."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "question": {
                "type": "string",
                "description": "The question or prompt to show the user in Telegram.",
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "List of button labels to present (any number of choices).",
            },
            "allow_custom": {
                "type": "boolean",
                "description": "Allow the user to type their own custom answer instead of tapping a button. Defaults to true.",
            },
            "columns": {
                "type": "integer",
                "description": "Buttons per row (1-4). Leave 0 for automatic layout.",
            },
            "timeout": {
                "type": "integer",
                "description": "Seconds to wait for a response before timing out (default 300, max 1800).",
            },
        },
        "required": ["question"],
    },
}


def questions_dir() -> Path:
    custom = os.environ.get("HARVIS_TG_QUESTIONS_DIR")
    return Path(custom) if custom else Path.home() / ".harvis" / "tg_questions"


def _question_path(qid: str) -> Path:
    safe = "".join(ch for ch in str(qid) if ch.isalnum() or ch in ("-", "_"))
    return questions_dir() / f"{safe}.json"


def save_question(qid: str, data: dict) -> Path:
    qdir = questions_dir()
    qdir.mkdir(parents=True, exist_ok=True)
    path = _question_path(qid)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{qid}_", suffix=".tmp", dir=str(qdir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return path


def load_question(qid: str) -> dict | None:
    path = _question_path(qid)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _prune_old_questions(max_age_sec: float = 86400.0) -> None:
    qdir = questions_dir()
    if not qdir.is_dir():
        return
    cutoff = time.time() - max_age_sec
    for item in qdir.glob("*.json"):
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
        except OSError:
            pass


def build_reply_markup(
    qid: str,
    options: list[str],
    allow_custom: bool = True,
    columns: int = 0,
) -> dict | None:
    clean_opts = [str(opt).strip() for opt in (options or []) if str(opt).strip()]
    # Telegram caps inline keyboards at 100 buttons; reserve 1 slot for Custom if enabled.
    max_opts = 99 if allow_custom else 100
    clean_opts = clean_opts[:max_opts]

    if columns and 1 <= int(columns) <= 4:
        per_row = int(columns)
    elif clean_opts and len(clean_opts) <= 8 and max(len(o) for o in clean_opts) <= 16:
        per_row = 2
    else:
        per_row = 1

    rows: list[list[dict]] = []
    for i in range(0, len(clean_opts), per_row):
        row = [
            {
                "text": label[:64],
                "callback_data": f"tgq:{qid}:{i + j}",
            }
            for j, label in enumerate(clean_opts[i : i + per_row])
        ]
        rows.append(row)

    if allow_custom:
        rows.append([{"text": "✍️ Custom reply", "callback_data": f"tgq:{qid}:custom"}])

    return {"inline_keyboard": rows} if rows else None


def format_question_html(question: str, allow_custom: bool = True, has_options: bool = True) -> str:
    body = _html.escape(question.strip())
    if has_options and allow_custom:
        hint = "\n\n<i>Tap a button below or send your own message in chat.</i>"
    elif allow_custom:
        hint = "\n\n<i>Reply in chat with your answer.</i>"
    else:
        hint = "\n\n<i>Tap an option below to answer.</i>"
    return f"❓ <b>Question from HARVIS:</b>\n{body}{hint}"


def find_pending_for_chat(chat_id: int) -> dict | None:
    qdir = questions_dir()
    if not qdir.is_dir():
        return None
    now = time.time()
    candidates: list[dict] = []
    for path in qdir.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("status") != "pending" or not data.get("allow_custom", True):
            continue
        if now > float(data.get("expires_at") or 0):
            continue
        cids = [int(c) for c in (data.get("chat_ids") or [])]
        if int(chat_id) in cids:
            candidates.append(data)
    if not candidates:
        return None
    candidates.sort(key=lambda d: float(d.get("created_at") or 0), reverse=True)
    return candidates[0]


def resolve_question_by_button(qid: str, idx_str: str) -> tuple[str, dict | None]:
    record = load_question(qid)
    if not record or record.get("status") != "pending":
        return "stale", record
    if time.time() > float(record.get("expires_at") or 0):
        record["status"] = "timeout"
        save_question(qid, record)
        return "stale", record

    if idx_str == "custom":
        record["waiting_custom"] = True
        save_question(qid, record)
        return "wait_custom", record

    try:
        idx = int(idx_str)
    except ValueError:
        return "invalid", record

    options = record.get("options") or []
    if idx < 0 or idx >= len(options):
        return "invalid", record

    chosen = options[idx]
    record["status"] = "answered"
    record["answer"] = chosen
    record["source"] = "button"
    record["option_index"] = idx
    record["answered_at"] = time.time()
    save_question(qid, record)
    return "answered", record


def resolve_question_by_text(chat_id: int, text: str) -> dict | None:
    record = find_pending_for_chat(chat_id)
    if not record:
        return None
    record["status"] = "answered"
    record["answer"] = text
    record["source"] = "custom_text"
    record["option_index"] = None
    record["answered_at"] = time.time()
    save_question(record["qid"], record)
    return record


def _edit_message_plain(token: str, chat_id: int, msg_id: int, html_text: str) -> None:
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/editMessageText",
            json={
                "chat_id": chat_id,
                "message_id": msg_id,
                "text": html_text,
                "parse_mode": "HTML",
            },
            timeout=10,
        )
    except Exception:
        pass


def handler(args) -> dict:
    token = TELEGRAM_BOT_TOKEN or os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM")
    if not token:
        return {"success": False, "error": "TELEGRAM_BOT_TOKEN is not configured in .env."}

    chat_ids = list(TELEGRAM_ALLOWED_USERS or [])
    if not chat_ids:
        return {"success": False, "error": "TELEGRAM_ALLOWED_USERS is not configured in .env."}

    if isinstance(args, str):
        args = {"question": args}
    elif not isinstance(args, dict):
        args = {}

    question = str(args.get("question") or "").strip()
    if not question:
        return {"success": False, "error": "'question' is required."}

    raw_opts = args.get("options") or []
    if isinstance(raw_opts, str):
        options = [line.strip() for line in raw_opts.splitlines() if line.strip()]
    elif isinstance(raw_opts, list):
        options = [str(o).strip() for o in raw_opts if str(o).strip()]
    else:
        options = []

    allow_custom = True if args.get("allow_custom") is None else bool(args.get("allow_custom"))
    if not options and not allow_custom:
        allow_custom = True

    try:
        columns = int(args.get("columns") or 0)
    except (TypeError, ValueError):
        columns = 0

    try:
        timeout = int(args.get("timeout") or 300)
    except (TypeError, ValueError):
        timeout = 300
    timeout = max(5, min(timeout, 1800))

    _prune_old_questions()
    qid = uuid.uuid4().hex[:10]
    now = time.time()
    record = {
        "qid": qid,
        "question": question,
        "options": options[: (99 if allow_custom else 100)],
        "allow_custom": allow_custom,
        "chat_ids": [int(c) for c in chat_ids],
        "messages": {},
        "status": "pending",
        "waiting_custom": False,
        "answer": None,
        "source": None,
        "option_index": None,
        "created_at": now,
        "expires_at": now + timeout,
    }
    save_question(qid, record)

    markup = build_reply_markup(qid, record["options"], allow_custom=allow_custom, columns=columns)
    html_text = format_question_html(question, allow_custom=allow_custom, has_options=bool(record["options"]))
    base_url = f"https://api.telegram.org/bot{token}"

    sent_msgs: dict[str, int] = {}
    for cid in record["chat_ids"]:
        payload = {"chat_id": cid, "text": html_text, "parse_mode": "HTML"}
        if markup:
            payload["reply_markup"] = markup
        try:
            resp = requests.post(f"{base_url}/sendMessage", json=payload, timeout=10)
            if resp.status_code == 200:
                msg_id = (resp.json().get("result") or {}).get("message_id")
                if msg_id:
                    sent_msgs[str(cid)] = int(msg_id)
        except Exception:
            pass

    if not sent_msgs:
        record["status"] = "error"
        save_question(qid, record)
        return {"success": False, "error": "Failed to send question message to Telegram."}

    record["messages"] = sent_msgs
    save_question(qid, record)

    cancel_evt = None
    try:
        from tools.system import STREAM_HOOKS
        hooks = STREAM_HOOKS.get()
        if isinstance(hooks, dict):
            cancel_evt = hooks.get("cancel_event")
    except Exception:
        pass

    deadline = now + timeout
    while time.time() < deadline:
        if cancel_evt is not None and cancel_evt.is_set():
            latest = load_question(qid) or record
            latest["status"] = "cancelled"
            save_question(qid, latest)
            for cid_s, mid in sent_msgs.items():
                _edit_message_plain(
                    token,
                    int(cid_s),
                    mid,
                    f"❓ <b>Question:</b> {_html.escape(question)}\n🛑 <i>Cancelled.</i>",
                )
            return {"success": False, "cancelled": True, "error": "Question cancelled by user."}

        latest = load_question(qid)
        if latest and latest.get("status") == "answered":
            answer = latest.get("answer") or ""
            source = latest.get("source") or "button"
            opt_idx = latest.get("option_index")
            return {
                "success": True,
                "output": f"User answered ({source}): {answer}",
                "answer": answer,
                "source": source,
                "option_index": opt_idx,
            }
        time.sleep(0.2)

    latest = load_question(qid) or record
    latest["status"] = "timeout"
    save_question(qid, latest)
    for cid_s, mid in sent_msgs.items():
        _edit_message_plain(
            token,
            int(cid_s),
            mid,
            f"❓ <b>Question:</b> {_html.escape(question)}\n⌛ <i>Timed out waiting for a reply.</i>",
        )
    return {"success": False, "error": f"Timed out after {timeout}s waiting for a Telegram response."}
