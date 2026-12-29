"""Tests for the HARVIS desktop companion used by HARVIS Mobile."""

import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from brain import mobile_companion as mc


class FakeActions:
    def __init__(self):
        self.calls = []
        self.fail_screenshot = False

    def screenshot(self):
        self.calls.append(("screenshot",))
        if self.fail_screenshot:
            return {"success": False, "error": "no screenshot tool"}
        return {"success": True, "path": "/tmp/fake-shot.png"}

    def read_file(self, path):
        self.calls.append(("read_file", path))
        return b"\x89PNG\r\n\x1a\nfake"

    def click(self, x, y):
        self.calls.append(("click", x, y))
        return {"success": True, "output": f"Clicked ({x}, {y})"}

    def move_relative(self, dx, dy):
        self.calls.append(("move_relative", dx, dy))
        return {"success": True, "output": "moved"}

    def type_text(self, text):
        self.calls.append(("type_text", text))
        return {"success": True, "output": "typed"}

    def press_keys(self, combo):
        self.calls.append(("press_keys", combo))
        return {"success": True, "output": "pressed"}

    def scroll(self, dy):
        self.calls.append(("scroll", dy))
        return {"success": True, "output": "scrolled"}

    def volume(self, action, level=None):
        self.calls.append(("volume", action, level))
        return {"success": True, "output": f"volume {action} {level}"}

    def brightness(self, action, level=None):
        self.calls.append(("brightness", action, level))
        return {"success": True, "output": f"brightness {action} {level}"}

    def media(self, action):
        self.calls.append(("media", action))
        return {"success": True, "output": f"media {action}"}

    def media_status(self):
        return {"volume": 42, "muted": False, "brightness": 70, "player": "spotify", "title": "Track", "status": "Playing"}

    def daemons(self):
        return [
            {"unit": "byteai.service", "description": "HARVIS bridge", "active": "active", "sub": "running", "pid": 123},
            {"unit": "harvis-tui.service", "description": "HARVIS TUI", "active": "inactive", "sub": "dead", "pid": 0},
        ]

    def logs(self, unit, lines=120):
        self.calls.append(("logs", unit, lines))
        return f"log line for {unit} ({lines})"

    def stop(self, unit):
        self.calls.append(("stop", unit))
        if not mc.UNIT_RE.match(unit or ""):
            return {"ok": False, "error": "Invalid unit name"}
        if not unit.lower().startswith(mc.ALLOWED_UNIT_PREFIXES):
            return {"ok": False, "error": "Unit is not a HARVIS service"}
        return {"ok": True, "unit": unit}

    def transcribe(self, audio_bytes, ext="m4a"):
        self.calls.append(("transcribe", len(audio_bytes), ext))
        return "transcribed hello harvis"

    def tts(self, text, *, voice_id=None, model_id=None, api_key=None):
        self.calls.append(("tts", text, voice_id, model_id))
        if text == "__NO_KEY__":
            raise PermissionError("ELEVENLABS_API_KEY not configured in ~/.tokens")
        return b"ID3fake-mp3-bytes"


@pytest.fixture()
def server(tmp_path):
    state_file = tmp_path / "companion.json"
    actions = FakeActions()
    srv = mc.make_server("127.0.0.1", 0, state_file=state_file, actions_obj=actions)
    srv.fs_root = tmp_path
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, state_file, actions, srv
    srv.shutdown()
    srv.server_close()


def request(base, method, path, body=None, token=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(base + path, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw)
    except urllib.error.HTTPError as err:
        raw = err.read()
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, raw


def pair_device(base, state_file, code="123456"):
    state = mc.load_state(state_file)
    state["codes"][code] = {"expires": time.time() + 600, "created": time.time()}
    mc.save_state(state, state_file)
    status, body = request(base, "POST", "/companion/pair", {"code": code, "device": "Pixel"})
    assert status == 200, body
    return body["token"]


def test_health_is_public(server):
    base, _, _, _ = server
    status, body = request(base, "GET", "/health")
    assert status == 200
    assert body["ok"] is True
    assert body["service"] == "harvis-mobile-companion"


def test_endpoints_require_bearer_token(server):
    base, _, _, _ = server
    for method, path in [("GET", "/companion/stats"), ("GET", "/companion/daemons"), ("GET", "/companion/screenshot"), ("POST", "/companion/desktop/input")]:
        status, _ = request(base, method, path, {} if method == "POST" else None)
        assert status == 401
    status, _ = request(base, "GET", "/companion/stats", token="wrong-token")
    assert status == 401


def test_pairing_flow_issues_token_and_consumes_code(server):
    base, state_file, _, _ = server
    state = mc.load_state(state_file)
    code = mc.create_pair_code(state)
    mc.save_state(state, state_file)
    assert len(code) == 6 and code.isdigit()
    status, body = request(base, "POST", "/companion/pair", {"code": code, "device": "Pixel 9"})
    assert status == 200
    token = body["token"]
    assert len(token) > 20
    saved = mc.load_state(state_file)
    assert token in saved["devices"]
    assert saved["devices"][token]["device"] == "Pixel 9"
    assert code not in saved["codes"]
    # Code cannot be reused.
    status2, _ = request(base, "POST", "/companion/pair", {"code": code, "device": "Other"})
    assert status2 == 404
    # Token works.
    status3, stats = request(base, "GET", "/companion/stats", token=token)
    assert status3 == 200
    assert "cpu_percent" in stats


def test_expired_code_rejected(server):
    base, state_file, _, _ = server
    state = mc.load_state(state_file)
    state["codes"]["654321"] = {"expires": time.time() - 5, "created": time.time() - 700}
    mc.save_state(state, state_file)
    status, body = request(base, "POST", "/companion/pair", {"code": "654321", "device": "Pixel"})
    assert status == 401
    assert "expired" in body["error"].lower()


def test_pairing_is_rate_limited(server):
    base, _, _, _ = server
    statuses = []
    for _ in range(mc.PAIR_MAX_ATTEMPTS + 1):
        status, _ = request(base, "POST", "/companion/pair", {"code": "000000", "device": "Pixel"})
        statuses.append(status)
    assert statuses[: mc.PAIR_MAX_ATTEMPTS] == [404] * mc.PAIR_MAX_ATTEMPTS
    assert statuses[-1] == 429


def test_stats_shape(server):
    base, state_file, _, _ = server
    token = pair_device(base, state_file)
    status, stats = request(base, "GET", "/companion/stats", token=token)
    assert status == 200
    for key in ("cpu_percent", "ram_used_mb", "ram_total_mb", "disk_used_gb", "disk_total_gb", "battery_percent", "battery_charging", "hostname", "uptime_hours", "load1"):
        assert key in stats
    assert 0 <= stats["cpu_percent"] <= 100
    assert stats["ram_total_mb"] > 0
    assert stats["disk_total_gb"] > 0


def test_daemons_logs_and_safe_kill(server):
    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    status, body = request(base, "GET", "/companion/daemons", token=token)
    assert status == 200
    assert [d["unit"] for d in body["data"]] == ["byteai.service", "harvis-tui.service"]
    status, logs = request(base, "GET", "/companion/daemons/byteai.service/logs?lines=50", token=token)
    assert status == 200
    assert "byteai.service (50)" in logs["logs"]
    status, _ = request(base, "GET", "/companion/daemons/bad%20name/logs", token=token)
    assert status == 400
    status, res = request(base, "POST", "/companion/daemons/byteai.service/kill", {}, token=token)
    assert status == 200 and res["ok"] is True
    status, _ = request(base, "POST", "/companion/daemons/sshd.service/kill", {}, token=token)
    assert status == 403
    status, _ = request(base, "POST", "/companion/daemons/not-a-unit/kill", {}, token=token)
    assert status == 400
    assert ("stop", "byteai.service") in actions.calls


def test_screenshot_returns_png_bytes(server):
    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    status, data = request(base, "GET", "/companion/screenshot", token=token)
    assert status == 200
    assert data.startswith(b"\x89PNG")
    actions.fail_screenshot = True
    status, body = request(base, "GET", "/companion/screenshot", token=token)
    assert status == 500
    assert "no screenshot tool" in body["error"]


def test_remote_input_maps_actions(server):
    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    cases = [
        ({"type": "click", "x": 100, "y": 200}, ("click", 100, 200)),
        ({"type": "move", "dx": -30, "dy": 15}, ("move_relative", -30, 15)),
        ({"type": "type", "text": "hello"}, ("type_text", "hello")),
        ({"type": "key", "key": "ENTER"}, ("press_keys", "ENTER")),
        ({"type": "scroll", "dy": 5}, ("scroll", 5)),
    ]
    for payload, expected in cases:
        status, body = request(base, "POST", "/companion/desktop/input", payload, token=token)
        assert status == 200, body
        assert expected in actions.calls
    status, _ = request(base, "POST", "/companion/desktop/input", {"type": "teleport"}, token=token)
    assert status == 400
    status, _ = request(base, "POST", "/companion/desktop/input", {"type": "click", "x": "abc", "y": 1}, token=token)
    assert status == 400


def test_media_volume_brightness(server):
    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    status, media = request(base, "GET", "/companion/desktop/media", token=token)
    assert status == 200
    assert media["volume"] == 42 and media["title"] == "Track"
    status, _ = request(base, "POST", "/companion/desktop/volume", {"level": 150}, token=token)
    assert status == 200
    assert ("volume", "set", 100) in actions.calls
    status, _ = request(base, "POST", "/companion/desktop/brightness", {"level": -5}, token=token)
    assert status == 200
    assert ("brightness", "set", 0) in actions.calls
    status, _ = request(base, "POST", "/companion/desktop/media", {"action": "play_pause"}, token=token)
    assert status == 200
    assert ("media", "play_pause") in actions.calls
    status, _ = request(base, "POST", "/companion/desktop/media", {"action": "mute"}, token=token)
    assert status == 200
    assert ("volume", "mute", None) in actions.calls
    status, _ = request(base, "POST", "/companion/desktop/media", {"action": "explode"}, token=token)
    assert status == 400


def test_unknown_route_404(server):
    base, state_file, _, _ = server
    token = pair_device(base, state_file)
    status, _ = request(base, "GET", "/companion/nope", token=token)
    assert status == 404


def test_cli_pair_code_and_status(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HARVIS_COMPANION_HOME", str(tmp_path))
    assert mc.main(["--pair-code"]) == 0
    out = capsys.readouterr().out
    assert "Companion pairing code:" in out
    assert mc.main(["--status"]) == 0
    out2 = capsys.readouterr().out
    assert "Pending codes: 1" in out2
    state = mc.load_state()
    token = "tok_test"
    state["devices"][token] = {"device": "Pixel", "paired_at": "now", "ip": "127.0.0.1"}
    mc.save_state(state)
    assert mc.main(["--revoke", "Pixel"]) == 0


def test_fs_write_mkdir_delete_and_stt(server, tmp_path):
    import base64
    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    ws = tmp_path / "ws"
    ws.mkdir()

    # mkdir
    st, body = request(base, "POST", "/companion/fs/mkdir", {"path": "sub/dir", "directory": str(ws)}, token=token)
    assert st == 200 and body["ok"] is True
    assert (ws / "sub" / "dir").is_dir()

    # utf-8 write
    st, body = request(base, "POST", "/companion/fs/write", {"path": "sub/dir/hello.txt", "directory": str(ws), "content": "hi harvis"}, token=token)
    assert st == 200 and body["bytes"] == 9
    assert (ws / "sub" / "dir" / "hello.txt").read_text() == "hi harvis"

    # base64 write
    raw_b64 = base64.b64encode(b"\x00\x01\x02").decode()
    st, body = request(base, "POST", "/companion/fs/write", {"path": "bin.dat", "directory": str(ws), "content": raw_b64, "encoding": "base64"}, token=token)
    assert st == 200 and (ws / "bin.dat").read_bytes() == b"\x00\x01\x02"

    # traversal rejected
    st, _ = request(base, "POST", "/companion/fs/write", {"path": "../../escape.txt", "directory": str(ws), "content": "x"}, token=token)
    assert st == 400

    # delete file and dir
    st, _ = request(base, "POST", "/companion/fs/delete", {"path": "sub/dir/hello.txt", "directory": str(ws)}, token=token)
    assert st == 200 and not (ws / "sub" / "dir" / "hello.txt").exists()
    st, _ = request(base, "POST", "/companion/fs/delete", {"path": "sub", "directory": str(ws)}, token=token)
    assert st == 200 and not (ws / "sub").exists()

    # stt
    audio_b64 = base64.b64encode(b"fakeaudio").decode()
    st, body = request(base, "POST", "/companion/stt", {"audio": audio_b64, "ext": "m4a"}, token=token)
    assert st == 200 and body["text"] == "transcribed hello harvis"
    assert ("transcribe", 9, "m4a") in actions.calls
    assert "tok_test" not in mc.load_state()["devices"]


def test_tts_status_and_synthesis(server, tmp_path, monkeypatch):
    import base64

    base, state_file, actions, _ = server
    token = pair_device(base, state_file)
    tok_file = tmp_path / ".tokens"
    tok_file.write_text('ELEVENLABS_API_KEY="test-eleven-key"\n', encoding="utf-8")
    monkeypatch.setattr(mc, "TOKENS_PATH", tok_file)
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)

    st, status_body = request(base, "GET", "/companion/tts/status", token=token)
    assert st == 200 and status_body["configured"] is True
    assert status_body["default_voice_id"] == "rrIua2BxiuHg5SA4dAwK"
    assert status_body["default_model_id"] == "eleven_v3"

    st, body = request(
        base,
        "POST",
        "/companion/tts",
        {"text": "[calm] Hello Harold.", "voice_id": "rrIua2BxiuHg5SA4dAwK", "model_id": "eleven_v3"},
        token=token,
    )
    assert st == 200 and body["ok"] is True
    assert base64.b64decode(body["audio"]) == b"ID3fake-mp3-bytes"
    assert ("tts", "[calm] Hello Harold.", "rrIua2BxiuHg5SA4dAwK", "eleven_v3") in actions.calls

    st, err_body = request(base, "POST", "/companion/tts", {"text": "__NO_KEY__"}, token=token)
    assert st == 503
    assert "ELEVENLABS_API_KEY" in err_body["error"]


def test_click_to_pair_link_allows_reopen_and_renders_clean_redirect(server, monkeypatch):
    import urllib.request

    base, state_file, _, _ = server
    state = mc.load_state(state_file)
    link_token = mc.create_pair_link(
        state,
        desktop_url="http://10.254.60.36:18801",
        companion_url="http://10.254.60.36:18792",
    )
    mc.save_state(state, state_file)
    monkeypatch.setattr(mc, "_local_opencode_pair_code", lambda: ("OC9999", ""))

    # Simulate a Telegram/browser link preview GET followed by the user's real GET.
    for _ in range(2):
        with urllib.request.urlopen(f"{base}/pair/{link_token}", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
        assert "harvis://pair?" in html
        assert "OC9999" in html
        assert "S.browser_fallback_url" not in html
        assert "Pairing link problem" not in html
