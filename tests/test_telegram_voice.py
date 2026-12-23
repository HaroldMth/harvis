"""Tests for ElevenLabs eleven_v3 TTS helpers and Telegram two-way voice mode."""
import asyncio
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from audio import elevenlabs


def test_prepare_speech_text_preserves_eleven_v3_tags_and_cleans_markdown():
    raw = (
        "<think>internal plan here</think>\n"
        "[via Telegram] **Got it**, Harold! [soft chuckle] Let me check `server.py`.\n"
        "[excited] Everything is running — check https://example.com/status right now!\n"
        "<break time=\"1s\"/>\n"
        "```python\nprint('secret code')\n```\n"
        "[warmly, reassuring] All done! ✅"
    )
    speech = elevenlabs.prepare_speech_text(raw)
    assert "internal plan" not in speech
    assert "[via Telegram]" not in speech
    assert "<break" not in speech
    assert "https://example.com" not in speech
    assert "print('secret code')" not in speech
    assert "[soft chuckle]" in speech
    assert "[excited]" in speech
    assert "[warmly, reassuring]" in speech
    assert "Got it, Harold!" in speech

    stripped = elevenlabs.strip_audio_tags(speech)
    assert "[soft chuckle]" not in stripped
    assert "[excited]" not in stripped
    assert "Got it, Harold!" in stripped


def test_synthesize_elevenlabs_uses_v3_and_configured_voice_id(monkeypatch):
    captured = {}

    class FakeResp:
        status_code = 200
        content = b"OggS\x00\x02fakeopusdata"
        text = ""

    def fake_post(url, headers=None, json=None, timeout=35):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResp()

    monkeypatch.setattr(elevenlabs.requests, "post", fake_post)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "el-test-key")

    notes = elevenlabs.synthesize_voice_notes("[excited] Voice mode active, **Harold**!")
    assert len(notes) == 1
    assert notes[0]["bytes"].startswith(b"OggS")
    assert notes[0]["provider"] == "elevenlabs"
    assert notes[0]["spoken_text"] == "Voice mode active, Harold!"
    assert elevenlabs.DEFAULT_VOICE_ID == "rrIua2BxiuHg5SA4dAwK"
    assert f"/{elevenlabs.DEFAULT_VOICE_ID}?output_format=opus_48000_64" in captured["url"]
    assert captured["headers"]["xi-api-key"] == "el-test-key"
    assert captured["json"]["model_id"] == "eleven_v3"
    assert captured["json"]["voice_settings"]["stability"] == 0.0
    assert "[excited]" in captured["json"]["text"]


def test_split_speech_chunks_respects_limit():
    text = ". ".join(f"[calm] Sentence number {i}" for i in range(60)) + "."
    chunks = elevenlabs.split_speech_chunks(text, max_chars=250)
    assert len(chunks) > 1
    assert all(len(c) <= 250 for c in chunks)


def test_telegram_voice_mode_toggle_voice_input_and_midrun_background_chat(monkeypatch, tmp_path):
    pytest.importorskip("telegram")
    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
    import brain.harness as harness
    import brain.router as router
    import telegram_bot.bot as bot
    import telegram_bot.tg_io as tio
    from brain.state_manager import TaskManager

    class VoiceFakeTG:
        def __init__(self):
            self.events = []
            self.ids = 0

        def new_id(self):
            self.ids += 1
            return self.ids

        def voices(self):
            return [e for e in self.events if e["kind"] == "voice"]

    class FakeVoiceMsg:
        def __init__(self, tg, chat_id=1):
            self.tg = tg
            self.chat_id = chat_id
            self.message_id = tg.new_id()
            self.reply_to_message = None
            self.text = ""
            self.voice = None
            self.audio = None

        async def reply_text(self, text, parse_mode=None, reply_markup=None, **kw):
            self.tg.events.append({"kind": "send", "text": text, "mode": parse_mode, "markup": reply_markup})
            return FakeVoiceMsg(self.tg, self.chat_id)

        async def reply_voice(self, voice_file, caption=None, parse_mode=None, reply_markup=None, **kw):
            data = voice_file.read() if hasattr(voice_file, "read") else b""
            self.tg.events.append({"kind": "voice", "bytes": data, "caption": caption or "", "markup": reply_markup})
            return FakeVoiceMsg(self.tg, self.chat_id)

        async def edit_text(self, text, parse_mode=None, reply_markup=None, **kw):
            self.tg.events.append({"kind": "edit", "text": text})

        async def delete(self):
            self.tg.events.append({"kind": "delete", "id": self.message_id})

    tg = VoiceFakeTG()
    saved_msgs = []
    monkeypatch.setattr(bot, "VOICE_MODE_FILE", str(tmp_path / "voice_mode.json"))
    bot.VOICE_USERS.clear()
    bot.RUNNING.clear()
    bot.QUEUES.clear()
    bot.ACTIVE_CANCELS.clear()
    bot.ACTIVE_RUNNERS.clear()
    bot.ACTIVE_STEERS.clear()
    bot.ACTIVE_TASK_STATE.clear()
    monkeypatch.setattr(bot, "is_user_allowed", lambda uid, uname="": True)
    monkeypatch.setattr(bot, "get_active_session", lambda uid: "general")
    monkeypatch.setattr(bot, "get_session_info", lambda sid: None)
    monkeypatch.setattr(bot, "update_session", lambda *a, **k: None)
    monkeypatch.setattr(bot, "get_history", lambda sid, limit=50: [])
    monkeypatch.setattr(bot, "save_message", lambda sid, role, c: saved_msgs.append((role, c)))
    monkeypatch.setattr(bot, "set_harvis_busy", lambda b: None)
    monkeypatch.setattr(harness, "dispatch", lambda n, a: {"success": True, "output": "ok"})
    monkeypatch.setattr(tio, "get_io", lambda cid: tio.ChatIO(gap=0.0, margin=0.0))

    class TM(TaskManager):
        def __init__(self, tid, **kw):
            super().__init__(tid, tasks_dir=str(tmp_path))

    monkeypatch.setattr(harness, "TaskManager", TM)

    # Stub ElevenLabs TTS and STT
    synth_calls = []

    def fake_synth(text, **kw):
        synth_calls.append(text)
        return [{"bytes": b"OggS\x00\x02voice", "mime": "audio/ogg", "ext": "ogg", "provider": "elevenlabs", "spoken_text": elevenlabs.strip_audio_tags(text)}]

    monkeypatch.setattr(elevenlabs, "synthesize_voice_notes", fake_synth)

    import audio.stt as stt_mod
    transcripts = iter(["start a long server check", "how is it going and also check nginx"])
    monkeypatch.setattr(stt_mod, "speech_to_text", lambda path: next(transcripts))

    def make_voice_update(uid=42):
        msg = FakeVoiceMsg(tg)

        class FakeTGFile:
            async def download_as_bytearray(self):
                return bytearray(b"OggS\x00\x02input")

        class FakeVoiceObj:
            file_name = "voice.ogg"
            mime_type = "audio/ogg"

            async def get_file(self):
                return FakeTGFile()

        msg.voice = FakeVoiceObj()
        return types.SimpleNamespace(
            effective_user=types.SimpleNamespace(id=uid, username="harold"),
            effective_chat=types.SimpleNamespace(id=1),
            effective_message=msg,
            message=msg,
        )

    # 1. Toggle /voice on and verify persisted state + welcome voice note
    u_cmd = types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=42, username="harold"),
        effective_chat=types.SimpleNamespace(id=1),
        effective_message=FakeVoiceMsg(tg),
        message=None,
    )
    ctx_on = types.SimpleNamespace(args=["on"])
    asyncio.run(bot.voice_command(u_cmd, ctx_on))
    assert bot.is_voice_mode(42) is True
    assert bot._load_voice_users() == {42}
    assert len(tg.voices()) == 1

    # 2. Send primary voice note -> starts background tool task; send second voice note mid-task ->
    #    gets IMMEDIATE voice reply while background worker ALSO steers and finishes with final voice note!
    seen_histories = []

    async def run_back_and_forth():
        u1 = make_voice_update(42)
        u2 = make_voice_update(42)
        loop = asyncio.get_running_loop()
        step_n = {"n": 0}

        def fake_complete(history, **kw):
            step_n["n"] += 1
            seen_histories.append((kw.get("enable_tools"), [dict(m) for m in history]))
            if kw.get("enable_tools") is False:
                return {"type": "text", "content": "[warmly] Checking the server right now, Harold — I'll check nginx too!"}
            if step_n["n"] == 1:
                fut = asyncio.run_coroutine_threadsafe(bot.voice_handler(u2, types.SimpleNamespace()), loop)
                fut.result(timeout=5)
                return {"type": "tool_call", "tool_name": "shell_exec", "tool_args": {"cmd": "uptime"}, "content": None}
            return {"type": "tool_call", "tool_name": "finish", "tool_args": {"success": True, "summary": "[excited] All checks passed including nginx, Harold!"}}

        monkeypatch.setattr(router, "complete", fake_complete)
        await bot.voice_handler(u1, types.SimpleNamespace())

    asyncio.run(run_back_and_forth())

    # Verify both mid-run voice reply AND final task completion voice reply were sent
    voices = tg.voices()
    assert len(voices) == 3  # 1 greeting + 1 mid-run back-and-forth + 1 final summary
    assert any("Checking the server right now" in v["caption"] for v in voices)
    assert any("All checks passed including nginx" in v["caption"] for v in voices)
    # Audio tags stripped cleanly from captions & DB saved messages
    assert all("[" not in v["caption"] for v in voices[1:])
    assert any("how is it going and also check nginx" in str(m) for _, h in seen_histories for m in h)
    assert all("[excited]" not in msg and "[warmly]" not in msg for _, msg in saved_msgs)


def test_telegram_text_message_handler_reaches_submit_query(monkeypatch, tmp_path):
    """Regression test: plain text messages must reach submit_query and reply."""
    pytest.importorskip("telegram")
    os.environ.setdefault("TELEGRAM_BOT_TOKEN", "test")
    import brain.harness as harness
    import brain.router as router
    import telegram_bot.bot as bot
    import telegram_bot.tg_io as tio
    from brain.state_manager import TaskManager

    sent_texts = []

    class FakeMsg:
        def __init__(self, text="hello harvis", chat_id=1, msg_id=1):
            self.text = text
            self.chat_id = chat_id
            self.message_id = msg_id
            self.reply_to_message = None

        async def reply_text(self, text, parse_mode=None, reply_markup=None, **kw):
            sent_texts.append(text)
            return FakeMsg(text=text, chat_id=self.chat_id, msg_id=self.message_id + 1)

        async def edit_text(self, text, parse_mode=None, reply_markup=None, **kw):
            sent_texts.append(text)

        async def delete(self):
            pass

    monkeypatch.setattr(bot, "VOICE_MODE_FILE", str(tmp_path / "voice_mode.json"))
    bot.VOICE_USERS.clear()
    bot.SHELL_SESSIONS.clear()
    bot.PENDING_PLANS.clear()
    bot.RUNNING.clear()
    bot.QUEUES.clear()
    bot.ACTIVE_CANCELS.clear()
    bot.ACTIVE_RUNNERS.clear()
    bot.ACTIVE_STEERS.clear()
    bot.ACTIVE_TASK_STATE.clear()

    monkeypatch.setattr(bot, "is_user_allowed", lambda uid, uname="": True)
    monkeypatch.setattr(bot, "get_active_session", lambda uid: "general")
    monkeypatch.setattr(bot, "get_session_info", lambda sid: None)
    monkeypatch.setattr(bot, "update_session", lambda *a, **k: None)
    monkeypatch.setattr(bot, "get_history", lambda sid, limit=50: [])
    monkeypatch.setattr(bot, "save_message", lambda sid, role, c: None)
    monkeypatch.setattr(bot, "set_harvis_busy", lambda b: None)
    monkeypatch.setattr(tio, "get_io", lambda cid: tio.ChatIO(gap=0.0, margin=0.0))

    class TM(TaskManager):
        def __init__(self, tid, **kw):
            super().__init__(tid, tasks_dir=str(tmp_path))

    monkeypatch.setattr(harness, "TaskManager", TM)

    calls = []

    def fake_complete(history, **kw):
        calls.append(history)
        return {
            "type": "tool_call",
            "tool_name": "finish",
            "tool_args": {"success": True, "summary": "Hey Harold, I am alive and replying!"},
        }

    monkeypatch.setattr(router, "complete", fake_complete)

    msg = FakeMsg(text="hello harvis")
    update = types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=42, username="harold"),
        effective_chat=types.SimpleNamespace(id=1),
        effective_message=msg,
        message=msg,
    )
    asyncio.run(bot.message_handler(update, types.SimpleNamespace()))

    assert len(calls) >= 1
    assert any("Hey Harold, I am alive and replying!" in t for t in sent_texts)
