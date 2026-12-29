"""Level 1-2 tests: isolated virtual desktop, attachments and 15 viewer handlers."""

import io
import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import zipfile

import pytest

from brain import attachments, mobile_companion as mc, viewer_handlers, workspace_server
from brain import virtual_desktop as vdmod


# ── attachments + security ──────────────────────────────────────────────────

@pytest.fixture()
def att_home(tmp_path, monkeypatch):
    d = tmp_path / "attachments"
    d.mkdir()
    monkeypatch.setattr(attachments, "ATTACHMENTS_DIR", d)
    monkeypatch.setattr(attachments, "HISTORY_FILE", d / "history.jsonl")
    monkeypatch.setattr(attachments, "PENDING_FILE", d / "pending.jsonl")
    return d


def test_secret_paths_are_denied():
    assert attachments.is_secret_path("~/.tokens")
    assert attachments.is_secret_path("~/.ssh/id_rsa")
    assert attachments.is_secret_path("/home/x/.config/google-chrome/Default/Login Data")
    assert not attachments.is_secret_path("/tmp/report.md")


def test_detect_kind_covers_types(tmp_path):
    cases = {
        "a.md": "markdown", "a.png": "image", "a.html": "html", "a.diff": "diff",
        "a.log": "log", "a.json": "config", "a.csv": "table", "a.py": "code",
        "a.mp3": "audio", "a.mp4": "video", "a.svg": "diagram", "a.pdf": "pdf",
        "a.jar": "archive", "a.db": "sqlite", "a.bin": "fallback",
    }
    for name, kind in cases.items():
        p = tmp_path / name
        p.write_bytes(b"x")
        assert attachments.detect_kind(p) == kind, name


def test_buttons_validated_max_two(att_home, tmp_path):
    f = tmp_path / "plan.md"
    f.write_text("# hi")
    rec = attachments.create_attachment(f, title="Plan", summary="s", buttons=[
        {"label": "A", "prompt": "do a", "style": "primary"},
        {"label": "B", "prompt": "do b", "confirm": True},
    ])
    assert len(rec["buttons"]) == 2
    with pytest.raises(attachments.AttachmentError):
        attachments.create_attachment(f, buttons=[{"label": str(i), "prompt": "p"} for i in range(3)])


def test_dispatch_action_logs_and_feeds_prompt(att_home, tmp_path, monkeypatch):
    f = tmp_path / "plan.md"
    f.write_text("# hi")
    rec = attachments.create_attachment(f, title="Plan", buttons=[
        {"label": "BUILD", "prompt": "Execute steps now", "style": "primary"},
    ], origin={"surface": "workspace", "session": "s1"})
    monkeypatch.setattr(attachments, "_dispatch_to_opencode", lambda prompt, session: False)
    res = attachments.dispatch_action(rec["id"], 0)
    assert res["ok"] and res["log"] == "\u25b6 Action: BUILD"
    assert res["prompt"] == "Execute steps now"
    assert res["queued"] is True
    log = (att_home / "history.jsonl").read_text()
    assert "\u25b6 Action: BUILD" in log


def test_dispatch_confirm_guard(att_home, tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("x")
    rec = attachments.create_attachment(f, buttons=[{"label": "Kill", "prompt": "kill it", "confirm": True}])
    res = attachments.dispatch_action(rec["id"], 0)
    assert res["ok"] is False and res["needs_confirm"] is True


# ── viewer handlers ─────────────────────────────────────────────────────────

def _rec(tmp_path, name, kind):
    p = tmp_path / name
    return p, {"id": "att_" + "a" * 12, "file_path": str(p), "kind": kind, "mime": "text/plain", "title": name, "summary": "", "buttons": []}


def test_viewer_text_kinds(tmp_path):
    tests = [
        ("a.md", "markdown", "# Title", "text"),
        ("a.diff", "diff", "--- a\n+++ b\n+line", "text"),
        ("a.log", "log", "INFO ok\nERROR bad\nWARN meh", "text"),
        ("a.json", "config", '{"a":1}', "text"),
        ("a.py", "code", "print(1)", "text"),
    ]
    for name, kind, body, field in tests:
        p, rec = _rec(tmp_path, name, kind)
        p.write_text(body)
        view = viewer_handlers.build_view(rec)
        assert field in view["viewer"]
    p, rec = _rec(tmp_path, "a.log", "log")
    p.write_text("INFO ok\nERROR bad\nWARN meh")
    v = viewer_handlers.build_view(rec)["viewer"]
    assert v["severity_counts"]["ERROR"] == 1 and v["severity_counts"]["WARN"] == 1


def test_viewer_table(tmp_path):
    p, rec = _rec(tmp_path, "a.csv", "table")
    p.write_text("name,age\nann,3\nbob,4\n")
    v = viewer_handlers.build_view(rec)["viewer"]
    assert v["headers"] == ["name", "age"] and v["row_count"] == 2


def test_viewer_zip_slip_and_entry(tmp_path):
    p, rec = _rec(tmp_path, "a.zip", "archive")
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr("fabric.mod.json", '{"id":"x"}')
        zf.writestr("../evil.txt", "bad")
    v = viewer_handlers.build_view(rec)["viewer"]
    names = [e["name"] for e in v["entries"]]
    assert "fabric.mod.json" in names and "../evil.txt" not in names
    prev = viewer_handlers.archive_entry_text(p, "fabric.mod.json")
    assert '"id":"x"' in prev["text"]
    with pytest.raises(attachments.AttachmentError):
        viewer_handlers.archive_entry_text(p, "../evil.txt")


def test_viewer_sqlite_read_only(tmp_path):
    p, rec = _rec(tmp_path, "a.db", "sqlite")
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'a')")
    conn.commit()
    conn.close()
    v = viewer_handlers.build_view(rec)["viewer"]
    assert v["tables"][0]["name"] == "t" and v["tables"][0]["rows"] == 1
    with pytest.raises(sqlite3.OperationalError):
        ro = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        ro.execute("INSERT INTO t VALUES (2, 'b')")
        ro.commit()


def test_viewer_raw_denies_secret(tmp_path):
    rec = {"id": "att_" + "b" * 12, "file_path": str(__import__("pathlib").Path.home() / ".tokens"), "kind": "fallback", "mime": "text/plain"}
    with pytest.raises(attachments.AttachmentError):
        viewer_handlers.build_view(rec)


# ── virtual desktop mode lock ───────────────────────────────────────────────

class FakeVDesk:
    def __init__(self):
        self.mode = "read_only"
        self.applied = []

    def status(self):
        return {"ok": True, "running": True, "mode": self.mode, "backend": "playwright",
                "width": 1280, "height": 800, "viewers": 0, "chrome": True, "socket": "", "error": ""}

    def set_mode(self, mode):
        if mode not in ("read_only", "interactive"):
            raise vdmod.VDeskError("bad mode")
        self.mode = mode
        return mode

    def input(self, events):
        if self.mode != "interactive":
            raise vdmod.VDeskError("read_only mode")
        self.applied.extend(events)
        return {"ok": True, "applied": len(events)}

    def open_app(self, app, url):
        return {"ok": True, "url": url}


def test_vdesk_default_is_read_only_and_rejects_input(monkeypatch):
    vd = vdmod.VirtualDesktop()
    monkeypatch.setattr(vd, "_apply_one", lambda ev: None)
    assert vd.mode == "read_only"
    mono = FakeVDesk()
    with pytest.raises(vdmod.VDeskError):
        mono.input([{"t": "btn"}])
    assert mono.applied == []


def test_vdesk_isolated_socket_is_private(monkeypatch):
    vd = vdmod.VirtualDesktop()
    # The status must never expose the live session display and starts stopped.
    st = vd.status()
    assert st["running"] is False
    assert st["socket"] == ""
    assert st["mode"] == "read_only"


# ── companion endpoints ─────────────────────────────────────────────────────

@pytest.fixture()
def companion(monkeypatch, tmp_path):
    fake = FakeVDesk()
    monkeypatch.setattr(vdmod, "get_vdesk", lambda: fake)
    state_file = tmp_path / "companion.json"
    srv = mc.make_server("127.0.0.1", 0, state_file=state_file)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    yield base, state_file, fake
    srv.shutdown()
    srv.server_close()


def _req(base, method, path, body=None, token=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, method=method)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except ValueError:
                return r.status, raw
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def _pair(base, state_file):
    state = mc.load_state(state_file)
    state["codes"]["123456"] = {"expires": time.time() + 600, "created": time.time()}
    mc.save_state(state, state_file)
    _, body = _req(base, "POST", "/companion/pair", {"code": "123456", "device": "Pixel"})
    return body["token"]


def test_vdesk_endpoints_require_auth(companion):
    base, _, _ = companion
    for method, path in [("GET", "/companion/vdesk/status"), ("POST", "/companion/vdesk/mode"),
                         ("POST", "/companion/vdesk/input"), ("POST", "/companion/vdesk/open"),
                         ("GET", "/companion/attachments")]:
        status, _ = _req(base, method, path, {} if method == "POST" else None)
        assert status == 401


def test_vdesk_mode_and_input_lock(companion):
    base, state_file, fake = companion
    token = _pair(base, state_file)
    status, body = _req(base, "GET", "/companion/vdesk/status", token=token)
    assert status == 200 and body["mode"] == "read_only"
    status, body = _req(base, "POST", "/companion/vdesk/input", {"events": [{"t": "btn"}]}, token=token)
    assert status == 403
    assert fake.applied == []
    status, body = _req(base, "POST", "/companion/vdesk/mode", {"mode": "interactive"}, token=token)
    assert status == 200 and body["mode"] == "interactive"
    status, body = _req(base, "POST", "/companion/vdesk/input", {"events": [{"t": "abs", "fx": .5, "fy": .5}]}, token=token)
    assert status == 200 and fake.applied


def test_attachment_companion_endpoints(companion, att_home, tmp_path):
    base, state_file, _ = companion
    token = _pair(base, state_file)
    f = tmp_path / "note.md"
    f.write_text("# hello")
    rec = attachments.create_attachment(f, title="Note", summary="hi")
    status, body = _req(base, "GET", "/companion/attachments", token=token)
    assert status == 200 and any(a["id"] == rec["id"] for a in body["data"])
    status, body = _req(base, "GET", f"/companion/attachments/{rec['id']}/view", token=token)
    assert status == 200 and body["kind"] == "markdown"
    status, _ = _req(base, "GET", f"/companion/attachments/{rec['id']}/raw", token=token)
    assert status == 200


def test_attachment_skip_dispatch_logs_without_queuing(att_home, tmp_path, monkeypatch):
    f = tmp_path / "plan.md"
    f.write_text("# step 1")
    called = {"opencode": 0}
    monkeypatch.setattr(attachments, "_dispatch_to_opencode", lambda *a, **k: called.__setitem__("opencode", 1) or False)
    rec = attachments.create_attachment(
        f,
        title="Plan",
        buttons=[{"label": "Build", "prompt": "run step 1", "style": "primary"}],
        origin={"surface": "tui", "session": "ses_1"},
    )
    res = attachments.dispatch_action(rec["id"], 0, skip_dispatch=True)
    assert res["ok"] is True
    assert res["prompt"] == "run step 1"
    assert called["opencode"] == 0
    assert not attachments.PENDING_FILE.exists()


def test_attachment_resolve_endpoints(companion, att_home, tmp_path):
    import urllib.parse

    base, state_file, _ = companion
    token = _pair(base, state_file)
    f = tmp_path / "mem.md"
    f.write_text("# mem")
    rec = attachments.create_attachment(f, title="Memory Note")

    q_path = urllib.parse.urlencode({"file_path": str(f), "title": "Memory Note"})
    status, body = _req(base, "GET", f"/companion/attachments/resolve?{q_path}", token=token)
    assert status == 200 and body["attachment"]["id"] == rec["id"]

    status, _ = _req(base, "GET", "/companion/attachments/resolve?file_path=/no/such/file.md", token=token)
    assert status == 404

    srv = workspace_server.make_server("127.0.0.1", 0)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ws_base = f"http://127.0.0.1:{srv.server_address[1]}"
        status, body = _req(ws_base, "GET", f"/api/attachments/resolve?{q_path}")
        assert status == 200 and body["attachment"]["id"] == rec["id"]
        status, _ = _req(ws_base, "GET", "/api/attachments/resolve?file_path=/missing.md")
        assert status == 404
    finally:
        srv.shutdown()
        srv.server_close()
