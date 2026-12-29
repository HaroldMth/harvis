"""Telegram parity for attachment cards: `att:<id>:<idx>` -> submit_query."""

import asyncio

from telegram_bot import bot as tg


class _User:
    id = 42
    username = "harold"


class _Msg:
    chat_id = 42

    async def reply_text(self, *a, **k):
        return None


class _Query:
    def __init__(self, data):
        self.data = data
        self.from_user = _User()
        self.message = _Msg()
        self.answered = None

    async def answer(self, text="", show_alert=False):
        self.answered = text


class _Update:
    def __init__(self, data):
        self.callback_query = _Query(data)
        self.effective_user = _User()
        self.message = _Msg()


def test_att_callback_routes_to_action(monkeypatch):
    monkeypatch.setattr(tg, "is_user_allowed", lambda *a, **k: True)
    called = {}

    async def fake_action(update, context, query, att_id, idx, confirm):
        called.update({"id": att_id, "idx": idx, "confirm": confirm})

    monkeypatch.setattr(tg, "_run_attachment_action", fake_action)
    update = _Update("att:att_aaaaaaaaaaaa:1")
    asyncio.run(tg.button_handler(update, None))
    assert called == {"id": "att_aaaaaaaaaaaa", "idx": 1, "confirm": False}


def test_attc_callback_is_confirm_variant(monkeypatch):
    monkeypatch.setattr(tg, "is_user_allowed", lambda *a, **k: True)
    called = {}

    async def fake_action(update, context, query, att_id, idx, confirm):
        called.update({"confirm": confirm})

    monkeypatch.setattr(tg, "_run_attachment_action", fake_action)
    asyncio.run(tg.button_handler(_Update("attc:att_aaaaaaaaaaaa:0"), None))
    assert called == {"confirm": True}


def test_att_callback_denied_for_unauthorized(monkeypatch):
    monkeypatch.setattr(tg, "is_user_allowed", lambda *a, **k: False)
    ran = {"v": False}

    async def fake_action(*a, **k):
        ran["v"] = True

    monkeypatch.setattr(tg, "_run_attachment_action", fake_action)
    update = _Update("att:att_aaaaaaaaaaaa:0")
    asyncio.run(tg.button_handler(update, None))
    assert ran["v"] is False
    assert "Denied" in (update.callback_query.answered or "")


def test_action_dispatches_prompt_to_submit_query(monkeypatch):
    import brain.attachments as att

    monkeypatch.setattr(
        att, "dispatch_action",
        lambda att_id, idx, confirm=False: {"ok": True, "log": "\u25b6 Action: BUILD", "prompt": "run steps", "dispatched": True},
    )
    sent = {}

    async def fake_submit(update, context, prompt_text, **kw):
        sent["prompt"] = prompt_text

    monkeypatch.setattr(tg, "submit_query", fake_submit)
    update = _Update("att:att_aaaaaaaaaaaa:0")
    asyncio.run(tg._run_attachment_action(update, None, update.callback_query, "att_aaaaaaaaaaaa", 0, False))
    assert sent["prompt"] == "run steps"


def test_action_confirms_before_dispatch(monkeypatch):
    import brain.attachments as att

    monkeypatch.setattr(att, "dispatch_action", lambda att_id, idx, confirm=False: {"ok": False, "needs_confirm": True, "label": "Kill"})
    edits = {}

    async def fake_edit(message, text, **k):
        edits["text"] = text

    monkeypatch.setattr(tg, "_safe_edit", fake_edit)
    update = _Update("att:att_aaaaaaaaaaaa:0")
    asyncio.run(tg._run_attachment_action(update, None, update.callback_query, "att_aaaaaaaaaaaa", 0, False))
    assert "Confirm" in edits.get("text", "")


def test_register_attachment_sink_works_without_running_loop_at_startup(monkeypatch, tmp_path):
    sent = []

    class FakeBot:
        async def send_photo(self, chat_id, fh, caption="", parse_mode=None, reply_markup=None):
            sent.append(("photo", chat_id, caption, reply_markup))

        async def send_document(self, chat_id, fh, caption="", parse_mode=None, reply_markup=None):
            sent.append(("doc", chat_id, caption, reply_markup))

    class FakeApp:
        def __init__(self):
            self.bot = FakeBot()
            self.post_init = None

    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    doc = tmp_path / "plan.md"
    doc.write_text("# Plan")

    app = FakeApp()
    # Calling outside a running event loop mirrors main() before app.run_polling()
    tg.register_attachment_sink(app)
    assert callable(app.post_init)

    async def exercise():
        await app.post_init(app)
        from brain.attachments import _surface_sink
        _surface_sink({"id": "att_111111111111", "file_path": str(img), "title": "Pic", "summary": "S1", "kind": "image", "buttons": [{"label": "Go", "prompt": "go"}], "origin": {"surface": "telegram", "chat_id": 99}})
        _surface_sink({"id": "att_222222222222", "file_path": str(doc), "title": "Plan", "summary": "S2", "kind": "markdown", "buttons": [], "origin": {"surface": "telegram", "chat_id": 99}})
        await tg._drain_attachment_futures(99)

    asyncio.run(exercise())
    assert len(sent) == 2
    assert sent[0][0] == "photo" and sent[0][1] == 99 and sent[0][3] is not None
    assert sent[1][0] == "doc" and sent[1][1] == 99 and sent[1][3] is None


def test_telegram_batch_attachments_retry_flood_and_fallback_to_document(monkeypatch, tmp_path):
    from telegram.error import BadRequest, RetryAfter
    from telegram_bot import tg_io as tio

    tio._IOS.clear()
    calls = []
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-image-data")

    class FlakyBot:
        def __init__(self):
            self.photo_attempts = 0

        async def send_photo(self, chat_id, fh, caption="", parse_mode=None, reply_markup=None, **kw):
            self.photo_attempts += 1
            if self.photo_attempts == 1:
                raise RetryAfter(1)
            raise BadRequest("PHOTO_INVALID_DIMENSIONS")

        async def send_document(self, chat_id, fh, caption="", parse_mode=None, reply_markup=None, **kw):
            calls.append(("document", chat_id, caption))
            return object()

    async def no_sleep(_):
        return None

    async def exercise():
        io = tio.ChatIO(gap=0.0, retries=3, patient_retries=5, sleep=no_sleep)
        res = await io.send_attachment(
            FlakyBot(),
            123,
            str(img),
            kind="image",
            caption="📎 <b>Shot</b>",
            patient=True,
        )
        assert res is not None

    asyncio.run(exercise())
    assert len(calls) == 1
    assert calls[0][0] == "document" and calls[0][1] == 123


def test_send_telegram_plugin_retries_429_and_falls_back_from_photo(monkeypatch, tmp_path):
    from tools.plugins import telegram_notify as tn

    monkeypatch.setattr(tn, "TELEGRAM_BOT_TOKEN", "test-token")
    monkeypatch.setattr(tn, "TELEGRAM_ALLOWED_USERS", [77])
    monkeypatch.setattr(tn, "save_message", lambda *a, **k: None)
    monkeypatch.setattr(tn.time, "sleep", lambda _: None)
    tn._CHAT_NEXT_TS.clear()

    f1 = tmp_path / "a.png"
    f1.write_bytes(b"\x89PNG\r\n\x1a\naaa")
    f2 = tmp_path / "b.md"
    f2.write_text("# B")

    posted = []

    class FakeResp:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self._body = body
            self.text = str(body)

        def json(self):
            return self._body

    def fake_post(url, data=None, files=None, json=None, timeout=None):
        endpoint = url.rsplit("/", 1)[-1]
        posted.append(endpoint)
        if endpoint == "sendPhoto" and posted.count("sendPhoto") == 1:
            return FakeResp(429, {"ok": False, "parameters": {"retry_after": 1}, "description": "Too Many Requests"})
        if endpoint == "sendPhoto":
            return FakeResp(400, {"ok": False, "description": "Bad Request: PHOTO_INVALID_DIMENSIONS"})
        return FakeResp(200, {"ok": True, "result": {}})

    monkeypatch.setattr(tn.requests, "post", fake_post)
    res = tn.handler({"file_paths": [str(f1), str(f2)], "message": "Batch"})
    assert res["success"] is True
    assert "sendPhoto" in posted
    assert posted.count("sendDocument") == 2
