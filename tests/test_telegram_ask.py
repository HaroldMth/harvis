"""Tests for interactive Telegram questions (many buttons + custom reply) and MCP exposure."""
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from brain import mcp_server
from tools.plugins import telegram_ask


def test_build_reply_markup_supports_many_buttons_and_custom_reply():
    opts = [f"Choice {i}" for i in range(15)]
    markup = telegram_ask.build_reply_markup("abc123", opts, allow_custom=True)
    rows = markup["inline_keyboard"]
    buttons = [b for row in rows for b in row]
    assert len(buttons) == 16  # 15 choices + 1 custom button
    assert buttons[0]["callback_data"] == "tgq:abc123:0"
    assert buttons[14]["callback_data"] == "tgq:abc123:14"
    assert buttons[-1]["callback_data"] == "tgq:abc123:custom"


def test_ask_telegram_resolves_via_button_and_custom_text(monkeypatch, tmp_path):
    monkeypatch.setenv("HARVIS_TG_QUESTIONS_DIR", str(tmp_path))
    monkeypatch.setattr(telegram_ask, "TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(telegram_ask, "TELEGRAM_ALLOWED_USERS", [12345])

    sent_payloads = []

    class FakeResp:
        status_code = 200

        def __init__(self, msg_id):
            self._msg_id = msg_id

        def json(self):
            return {"ok": True, "result": {"message_id": self._msg_id}}

    def fake_post(url, json=None, timeout=10):
        sent_payloads.append((url, json))
        if url.endswith("/sendMessage"):
            return FakeResp(99)
        return FakeResp(99)

    monkeypatch.setattr(telegram_ask.requests, "post", fake_post)

    # 1. Button tap flow with 10 custom options
    def tap_soon():
        for _ in range(50):
            files = list(tmp_path.glob("*.json"))
            if files:
                qid = files[0].stem
                status, _ = telegram_ask.resolve_question_by_button(qid, "7")
                assert status == "answered"
                return
            time.sleep(0.05)

    t = threading.Thread(target=tap_soon, daemon=True)
    t.start()
    res = telegram_ask.handler({
        "question": "Pick an option",
        "options": [f"Opt {i}" for i in range(10)],
        "timeout": 10,
    })
    t.join(timeout=5)
    assert res["success"] is True
    assert res["answer"] == "Opt 7"
    assert res["source"] == "button"
    assert res["option_index"] == 7

    # Clear first record
    for f in tmp_path.glob("*.json"):
        f.unlink()

    # 2. Custom free-text reply flow
    def reply_soon():
        for _ in range(50):
            rec = telegram_ask.find_pending_for_chat(12345)
            if rec:
                answered = telegram_ask.resolve_question_by_text(12345, "Deploy to staging instead")
                assert answered is not None
                return
            time.sleep(0.05)

    t2 = threading.Thread(target=reply_soon, daemon=True)
    t2.start()
    res2 = telegram_ask.handler({
        "question": "Where should I deploy?",
        "options": ["Prod", "Dev"],
        "allow_custom": True,
        "timeout": 10,
    })
    t2.join(timeout=5)
    assert res2["success"] is True
    assert res2["answer"] == "Deploy to staging instead"
    assert res2["source"] == "custom_text"


def test_ask_telegram_cancels_cleanly_on_cancel_event(monkeypatch, tmp_path):
    monkeypatch.setenv("HARVIS_TG_QUESTIONS_DIR", str(tmp_path))
    monkeypatch.setattr(telegram_ask, "TELEGRAM_BOT_TOKEN", "fake-token")
    monkeypatch.setattr(telegram_ask, "TELEGRAM_ALLOWED_USERS", [12345])

    class FakeResp:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"message_id": 77}}

    monkeypatch.setattr(telegram_ask.requests, "post", lambda *a, **kw: FakeResp())

    from tools.system import STREAM_HOOKS

    evt = threading.Event()
    evt.set()
    tok = STREAM_HOOKS.set({"cancel_event": evt})
    try:
        res = telegram_ask.handler({"question": "Cancel test?", "options": ["Yes", "No"], "timeout": 10})
    finally:
        STREAM_HOOKS.reset(tok)

    assert res["success"] is False and res.get("cancelled") is True


def test_ask_telegram_exposed_in_mcp_server():
    assert "ask_telegram" in mcp_server.EXPOSED_TOOLS
