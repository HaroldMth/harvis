"""HARVIS Workspace — a local web UI for chat, attachments and the virtual desktop.

Run standalone:  python main.py --workspace [--workspace-port 18793]
or:              python -m brain.workspace_server

Endpoints (all localhost, no auth needed because they bind 127.0.0.1):
  GET  /                              the single-page app
  GET  /api/attachments               recent attachment records
  GET  /api/attachments/<id>/view     shared viewer payload (15 kinds)
  GET  /api/attachments/<id>/raw      raw bytes
  POST /api/attachments/<id>/action   {"index":0,"confirm":false}
  GET  /api/vdesk/status
  POST /api/vdesk/mode                {"mode":"read_only|interactive"}
  GET  /api/vdesk/stream              MJPEG frames
  POST /api/vdesk/input               {"events":[...]}
  POST /api/chat                      {"prompt":"..."} -> bridge reply (best effort)
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from brain.attachments import (
    ATTACHMENTS_DIR,
    AttachmentError,
    dispatch_action,
    find_attachment,
    get_attachment,
    list_attachments,
)
from brain.viewer_handlers import build_view, read_raw

LOG = logging.getLogger("harvis.workspace")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18793
CHAT_FILE = ATTACHMENTS_DIR / "workspace_chat.jsonl"

_HTML_PATH = Path(__file__).with_name("workspace_ui.html")


def _read_chat(limit: int = 200) -> list[dict]:
    if not CHAT_FILE.exists():
        return []
    out = []
    for line in CHAT_FILE.read_text(encoding="utf-8", errors="ignore").splitlines()[-limit:]:
        try:
            out.append(json.loads(line))
        except Exception:
            continue
    return out


def _append_chat(role: str, text: str, extra: dict | None = None) -> dict:
    ATTACHMENTS_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"role": role, "text": text, "ts": time.time(), **(extra or {})}
    with CHAT_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry


def _bridge_reply(prompt: str) -> str:
    """Ask the local bridge. Tool execution stays in the TUI/agent surfaces."""
    import urllib.request

    body = json.dumps({
        "model": "harvis-auto",
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }).encode()
    req = urllib.request.Request(
        "http://127.0.0.1:18790/v1/chat/completions", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310
        data = json.loads(resp.read().decode())
    return (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""


class WorkspaceHandler(BaseHTTPRequestHandler):
    server_version = "HARVISWorkspace/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        LOG.debug("workspace: " + fmt, *args)

    def _json(self, code: int, obj) -> None:
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _bytes(self, code: int, data: bytes, ctype: str, extra_headers: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return {}
        try:
            obj = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}
        return obj if isinstance(obj, dict) else {}

    def _vdesk(self):
        from brain.virtual_desktop import get_vdesk
        return get_vdesk()

    # ── GET ─────────────────────────────────────────────────────────────
    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            html = _HTML_PATH.read_bytes() if _HTML_PATH.exists() else b"<h1>Workspace UI missing</h1>"
            self._bytes(200, html, "text/html; charset=utf-8")
            return
        if path == "/api/attachments":
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            history = []
            if (ATTACHMENTS_DIR / "history.jsonl").exists():
                for line in (ATTACHMENTS_DIR / "history.jsonl").read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]:
                    try:
                        history.append(json.loads(line))
                    except Exception:
                        continue
            self._json(200, {"data": list_attachments(limit), "history": history, "chat": _read_chat()})
            return
        if path == "/api/attachments/resolve":
            fp = (query.get("file_path") or [""])[0]
            ttl = (query.get("title") or [""])[0]
            rec = find_attachment(file_path=fp, title=ttl)
            if rec is None:
                self._json(404, {"error": "attachment not found"})
                return
            self._json(200, {"attachment": rec})
            return
        m = re.match(r"^/api/attachments/(att_[a-f0-9]{12})/view$", path)
        if m:
            try:
                payload = build_view(get_attachment(m.group(1)), entry=(query.get("entry") or [None])[0])
            except AttachmentError as exc:
                self._json(403 if "refused" in str(exc) else 404, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": f"viewer failed: {exc}"})
                return
            self._json(200, payload)
            return
        m = re.match(r"^/api/attachments/(att_[a-f0-9]{12})/raw$", path)
        if m:
            try:
                record = get_attachment(m.group(1))
                data, ctype = read_raw(record)
            except AttachmentError as exc:
                self._json(403 if "refused" in str(exc) else 404, {"error": str(exc)})
                return
            headers = {}
            if record.get("kind") == "html":
                ctype = "text/html; charset=utf-8"
                headers["Content-Security-Policy"] = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
            self._bytes(200, data, ctype, headers)
            return
        if path == "/api/vdesk/status":
            self._json(200, self._vdesk().status())
            return
        if path == "/api/vdesk/stream":
            self._vdesk_stream(query)
            return
        self._json(404, {"error": "not found"})

    # ── POST ────────────────────────────────────────────────────────────
    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        body = self._body()
        m = re.match(r"^/api/attachments/(att_[a-f0-9]{12})/action$", path)
        if m:
            try:
                res = dispatch_action(
                    m.group(1),
                    int(body.get("index", -1)),
                    bool(body.get("confirm", False)),
                    skip_dispatch=bool(body.get("skip_dispatch", False)),
                )
            except AttachmentError as exc:
                self._json(400, {"error": str(exc)})
                return
            if res.get("ok"):
                _append_chat("action", res.get("log", ""), {"attachment": m.group(1), "prompt": res.get("prompt", "")})
                _append_chat("user", res.get("prompt", ""), {"from_button": True})
            self._json(200 if (res.get("ok") or res.get("needs_confirm")) else 400, res)
            return
        if path == "/api/vdesk/mode":
            try:
                self._json(200, {"ok": True, "mode": self._vdesk().set_mode(str(body.get("mode", "")))})
            except Exception as exc:  # noqa: BLE001
                self._json(400, {"error": str(exc)})
            return
        if path == "/api/vdesk/input":
            vd = self._vdesk()
            if vd.mode != "interactive":
                self._json(403, {"error": "read_only mode: take control first"})
                return
            try:
                self._json(200, vd.input(body.get("events") or []))
            except Exception as exc:  # noqa: BLE001
                self._json(500, {"error": str(exc)})
            return
        if path == "/api/chat":
            prompt = str(body.get("prompt", "")).strip()
            if not prompt:
                self._json(400, {"error": "prompt required"})
                return
            _append_chat("user", prompt)
            try:
                reply = _bridge_reply(prompt)
            except Exception as exc:  # noqa: BLE001
                reply = f"(bridge unavailable: {exc})"
            _append_chat("assistant", reply)
            self._json(200, {"reply": reply})
            return
        self._json(404, {"error": "not found"})

    def _vdesk_stream(self, query: dict) -> None:
        def qint(name, default, lo, hi):
            try:
                return max(lo, min(hi, int((query.get(name) or [default])[0])))
            except (TypeError, ValueError):
                return default

        vd = self._vdesk()
        try:
            vd.open_stream(0, qint("q", 55, 20, 90), qint("fps", 10, 1, 20))
        except Exception as exc:  # noqa: BLE001
            self._json(503, {"error": str(exc)})
            return
        try:
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=harvisframe")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            seq, idle = 0, 0
            while True:
                new_seq, frame = vd.wait_frame(seq, 2.0)
                if new_seq == seq:
                    idle += 1
                    if idle < 5:
                        continue
                    idle = 0
                else:
                    seq, idle = new_seq, 0
                if frame:
                    head = b"--harvisframe\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                    self.wfile.write(head + frame + b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            vd.close_stream()


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), WorkspaceHandler)
    server.daemon_threads = True
    return server


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    server = make_server(host, port)
    LOG.info("HARVIS Workspace on http://%s:%s", host, port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = ap.parse_args()
    serve(args.host, args.port)
