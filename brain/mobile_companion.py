"""HARVIS desktop companion for HARVIS Mobile.

A small authenticated HTTP helper that gives the paired phone:
  * host stats (CPU, RAM, disk, battery, uptime, load)
  * media / volume / brightness status and controls
  * screenshot + remote input (click, pointer move, type, keys, scroll)
  * harvis-related systemd user units, logs and safe stop/kill

Run on the desktop:
    python -m brain.mobile_companion                # serve on 127.0.0.1:18792
    python -m brain.mobile_companion --pair-code    # create a 6-digit pairing code
    python -m brain.mobile_companion --status       # show paired devices

State (device tokens + pairing codes) lives in ~/.harvis/companion.json.
Nothing is hardcoded; tokens are random per device and codes expire.
"""

from __future__ import annotations

import argparse
import base64
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timezone
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

LOG = logging.getLogger("harvis.companion")

def _load_remote():
    """Lazy import so the companion still starts without remote-desktop deps."""
    try:
        from brain import remote_desktop as mod
    except ImportError:
        import remote_desktop as mod  # running from inside brain/
    return mod.get_remote()


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18792
CODE_TTL_SECONDS = 600
LINK_TTL_SECONDS = 900          # click-to-pair links: 15 min, single use
PAIR_WINDOW_SECONDS = 60
PAIR_MAX_ATTEMPTS = 5
MAX_BODY_BYTES = 1024 * 1024
MAX_UPLOAD_BYTES = 12 * 1024 * 1024
ALLOWED_UNIT_PREFIXES = ("byteai", "harvis", "opencode", "code-server")
UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+\.service$")
SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
PROJECT_ROOT = Path(__file__).resolve().parent.parent


DEFAULT_ELEVENLABS_VOICE_ID = "rrIua2BxiuHg5SA4dAwK"
DEFAULT_ELEVENLABS_MODEL_ID = "eleven_v3"
TOKENS_PATH = Path.home() / ".tokens"


def load_elevenlabs_api_key() -> str:
    env_val = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if env_val:
        return env_val
    tokens_file = TOKENS_PATH
    try:
        if tokens_file.is_file():
            for raw_line in tokens_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                if line.startswith("export "):
                    line = line[7:].strip()
                if line.startswith("ELEVENLABS_API_KEY="):
                    val = line.split("=", 1)[1].strip()
                    if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                        val = val[1:-1]
                    if val:
                        return val.strip()
    except OSError:
        pass
    return ""


# ── State ─────────────────────────────────────────────────────────────────────

def state_dir() -> Path:
    override = os.environ.get("HARVIS_COMPANION_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".harvis"


def state_path() -> Path:
    return state_dir() / "companion.json"


def load_state(path: Path | None = None) -> dict:
    p = path or state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("devices", {})
            data.setdefault("codes", {})
            data.setdefault("links", {})
            return data
    except (OSError, ValueError):
        pass
    return {"devices": {}, "codes": {}, "links": {}}


def save_state(state: dict, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(p)


def prune_codes(state: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    codes = state.get("codes", {})
    expired = [c for c, info in codes.items() if float(info.get("expires", 0)) < now]
    for c in expired:
        codes.pop(c, None)
    return bool(expired)


def create_pair_code(state: dict, ttl: int = CODE_TTL_SECONDS) -> str:
    prune_codes(state)
    existing = set(state.get("codes", {}))
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if code not in existing:
            break
    state.setdefault("codes", {})[code] = {"expires": time.time() + ttl, "created": time.time()}
    return code


# ── Click-to-pair links ───────────────────────────────────────────────────────
# A link token is what goes into a Telegram inline button. Tapping it opens
# http://<desktop>:18792/pair/<token>, which mints a *fresh* pairing bundle and
# bounces the phone into harvis://pair?... — so short code TTLs stop mattering.

def prune_links(state: dict, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    links = state.get("links", {})
    expired = [t for t, info in links.items() if float(info.get("expires", 0)) < now]
    for t in expired:
        links.pop(t, None)
    return bool(expired)


def create_pair_link(state: dict, *, desktop_url: str = "", companion_url: str = "", ttl: int = LINK_TTL_SECONDS) -> str:
    prune_links(state)
    token = secrets.token_urlsafe(18)
    state.setdefault("links", {})[token] = {
        "expires": time.time() + ttl,
        "created": time.time(),
        "desktop_url": desktop_url,
        "companion_url": companion_url,
    }
    return token


# ── Low-level system helpers ──────────────────────────────────────────────────

def _run(cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return 127, f"{cmd[0]} not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]} timed out"
    except Exception as exc:  # pragma: no cover - defensive
        return 1, str(exc)


def _read_text(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _desktop_art_bytes() -> tuple[bytes, str]:
    """Return the current desktop player artwork as (bytes, content_type).

    Reads MPRIS `mpris:artUrl` (file:// or http(s)://) exposed by playerctl so
    the phone can show album art for whatever the desktop is playing.
    """
    rc, out = _run(["playerctl", "metadata", "mpris:artUrl"], timeout=3)
    if rc != 0:
        return b"", ""
    raw = out.strip()
    if not raw:
        return b"", ""
    data = b""
    try:
        if raw.startswith("file://"):
            p = Path(unquote(urlparse(raw).path))
            if p.is_file() and p.stat().st_size <= 4 * 1024 * 1024:
                data = p.read_bytes()
        elif raw.startswith(("http://", "https://")):
            req = urllib.request.Request(raw, headers={"User-Agent": "HARVIS-companion"})
            with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
                data = resp.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                data = b""
    except Exception:
        return b"", ""
    if not data:
        return b"", ""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        ctype = "image/png"
    elif data[:3] == b"\xff\xd8\xff":
        ctype = "image/jpeg"
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ctype = "image/webp"
    elif data[:6] in (b"GIF87a", b"GIF89a"):
        ctype = "image/gif"
    else:
        ctype = "application/octet-stream"
    return data, ctype


def _cpu_times() -> tuple[int, int] | None:
    parts = _read_text("/proc/stat").splitlines()
    if not parts or not parts[0].startswith("cpu "):
        return None
    nums = [int(x) for x in parts[0].split()[1:] if x.isdigit()]
    if len(nums) < 4:
        return None
    idle = nums[3] + (nums[4] if len(nums) > 4 else 0)
    return sum(nums), idle


def cpu_percent(sample_seconds: float = 0.12) -> float:
    first = _cpu_times()
    if first is None:
        return 0.0
    time.sleep(sample_seconds)
    second = _cpu_times()
    if second is None:
        return 0.0
    total = second[0] - first[0]
    idle = second[1] - first[1]
    if total <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1.0 - idle / total) * 100.0)), 1)


def memory_mb() -> tuple[float, float]:
    info: dict[str, int] = {}
    for line in _read_text("/proc/meminfo").splitlines():
        m = re.match(r"^(\w+):\s+(\d+)", line)
        if m:
            info[m.group(1)] = int(m.group(2))
    total = info.get("MemTotal", 0) / 1024.0
    avail = info.get("MemAvailable", info.get("MemFree", 0)) / 1024.0
    return round(max(0.0, total - avail), 1), round(total, 1)


def battery_info() -> tuple[int, bool]:
    base = Path("/sys/class/power_supply")
    if not base.is_dir():
        return 0, False
    for entry in sorted(base.iterdir()):
        name = entry.name.upper()
        if not (name.startswith("BAT") or name.startswith("BATT")):
            continue
        try:
            pct = int((entry / "capacity").read_text().strip())
        except (OSError, ValueError):
            continue
        status = _read_text(str(entry / "status")).strip().lower()
        return max(0, min(100, pct)), status in ("charging", "full")
    return 0, False


def uptime_hours() -> float:
    raw = _read_text("/proc/uptime").split()
    try:
        return round(float(raw[0]) / 3600.0, 2)
    except (IndexError, ValueError):
        return 0.0


def collect_stats() -> dict:
    ram_used, ram_total = memory_mb()
    try:
        disk = shutil.disk_usage("/")
        disk_used_gb = round(disk.used / (1024 ** 3), 1)
        disk_total_gb = round(disk.total / (1024 ** 3), 1)
    except OSError:
        disk_used_gb = disk_total_gb = 0.0
    try:
        load1 = round(os.getloadavg()[0], 2)
    except OSError:
        load1 = 0.0
    batt, charging = battery_info()
    return {
        "cpu_percent": cpu_percent(),
        "ram_used_mb": ram_used,
        "ram_total_mb": ram_total,
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "battery_percent": batt,
        "battery_charging": charging,
        "hostname": socket.gethostname(),
        "uptime_hours": uptime_hours(),
        "load1": load1,
    }


def harvis_service_files() -> list[Path]:
    if not SYSTEMD_USER_DIR.is_dir():
        return []
    out = []
    for p in sorted(SYSTEMD_USER_DIR.glob("*.service")):
        n = p.name.lower()
        if any(k in n for k in ("harvis", "byteai", "opencode", "code-server")):
            out.append(p)
    return out


def list_daemons() -> list[dict]:
    names: dict[str, str] = {}
    for p in harvis_service_files():
        names[p.name] = ""
        txt = _read_text(str(p))
        m = re.search(r"^Description=(.+)$", txt, re.M)
        if m:
            names[p.name] = m.group(1).strip()
    rc, out = _run(["systemctl", "--user", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager"], timeout=6)
    if rc == 0:
        for line in out.splitlines():
            parts = line.split()
            if not parts:
                continue
            unit = parts[0]
            if any(k in unit.lower() for k in ("harvis", "byteai", "opencode", "code-server")):
                names.setdefault(unit, "")
    result = []
    for unit, desc in sorted(names.items()):
        active = sub = ""
        pid = 0
        rc2, out2 = _run(["systemctl", "--user", "show", unit, "--property=ActiveState,SubState,MainPID,Description", "--no-pager"], timeout=5)
        if rc2 == 0:
            props = dict(line.split("=", 1) for line in out2.splitlines() if "=" in line)
            active = props.get("ActiveState", "")
            sub = props.get("SubState", "")
            try:
                pid = int(props.get("MainPID", "0") or 0)
            except ValueError:
                pid = 0
            if props.get("Description"):
                desc = props["Description"]
        result.append({"unit": unit, "description": desc, "active": active, "sub": sub, "pid": pid})
    return result


def daemon_logs(unit: str, lines: int = 120) -> str:
    lines = max(5, min(1000, int(lines)))
    rc, out = _run(["journalctl", "--user", "-u", unit, "-n", str(lines), "--no-pager"], timeout=8)
    if rc == 0 and out.strip():
        return out
    rc2, out2 = _run(["systemctl", "--user", "status", unit, "--no-pager", "-n", str(lines)], timeout=8)
    return out2 if rc2 == 0 else (out or out2 or "No logs available")


def stop_daemon(unit: str) -> dict:
    if not UNIT_RE.match(unit or ""):
        return {"ok": False, "error": "Invalid unit name"}
    known = {d["unit"] for d in list_daemons()}
    if unit not in known and not unit.lower().startswith(ALLOWED_UNIT_PREFIXES):
        return {"ok": False, "error": "Unit is not a HARVIS service"}
    rc, out = _run(["systemctl", "--user", "stop", unit], timeout=10)
    if rc != 0:
        return {"ok": False, "error": out.strip() or "systemctl stop failed"}
    return {"ok": True, "unit": unit}


# ── Desktop actions (lazy imports so tests can substitute) ────────────────────

class DesktopActions:
    """Real desktop controls built on HARVIS tools (Wayland friendly)."""

    def screenshot(self) -> dict:
        from tools import desktop
        return desktop.screenshot()

    def read_file(self, path: str) -> bytes:
        return Path(path).read_bytes()

    def click(self, x: int, y: int) -> dict:
        from tools import eyes
        return eyes.desktop_click(x, y)

    def move_relative(self, dx: int, dy: int) -> dict:
        from tools import eyes, geometry
        pos = geometry.mouse_position()
        if pos is None:
            return {"success": False, "error": "Cursor position unavailable"}
        return eyes.desktop_move(pos[0] + dx, pos[1] + dy)

    def type_text(self, text: str) -> dict:
        from tools import eyes
        return eyes.desktop_type(text)

    def press_keys(self, combo: str) -> dict:
        from tools import eyes
        return eyes.desktop_press_keys(combo)

    def scroll(self, dy: int) -> dict:
        from tools import eyes
        return eyes.desktop_scroll(dy)

    def volume(self, action: str, level: int | None = None) -> dict:
        from tools import desktop
        return desktop.volume_control(action, level)

    def brightness(self, action: str, level: int | None = None) -> dict:
        from tools import desktop
        return desktop.brightness_control(action, level)

    def media(self, action: str) -> dict:
        from tools import desktop
        return desktop.media_control(action)

    def media_status(self) -> dict:
        player, title, artist, status = "", "", "", "Stopped"
        duration_ms, position_ms, art = 0, 0, ""
        rc, out = _run(
            [
                "playerctl",
                "metadata",
                "--format",
                "{{playerName}}\t{{artist}}\t{{title}}\t{{mpris:length}}\t{{position}}\t{{mpris:artUrl}}",
            ],
            timeout=3,
        )
        if rc == 0 and out.strip():
            parts = out.strip().split("\t")
            player = parts[0] if parts else ""
            artist = parts[1] if len(parts) > 1 else ""
            title = parts[2] if len(parts) > 2 else ""
            try:
                duration_ms = max(0, int(float(parts[3] or 0) / 1000)) if len(parts) > 3 else 0
            except ValueError:
                duration_ms = 0
            try:
                position_ms = max(0, int(float(parts[4] or 0) / 1000)) if len(parts) > 4 else 0
            except ValueError:
                position_ms = 0
            art = parts[5].strip() if len(parts) > 5 else ""
            rc2, st = _run(["playerctl", "status"], timeout=3)
            if rc2 == 0 and st.strip():
                status = st.strip()
        volume, muted = 0, False
        rc3, vol = _run(["pactl", "get-sink-volume", "@DEFAULT_SINK@"], timeout=3)
        if rc3 == 0:
            m = re.search(r"(\d+)%", vol)
            if m:
                volume = int(m.group(1))
        rc4, mute = _run(["pactl", "get-sink-mute", "@DEFAULT_SINK@"], timeout=3)
        if rc4 == 0:
            muted = "yes" in mute.lower()
        brightness = 0
        rc5, br = _run(["brightnessctl", "info"], timeout=3)
        if rc5 == 0:
            m = re.search(r"\((\d+)%\)", br)
            if m:
                brightness = int(m.group(1))
        return {
            "volume": volume,
            "muted": muted,
            "brightness": brightness,
            "player": player,
            "title": title,
            "artist": artist,
            "status": status,
            "duration": duration_ms,
            "position": position_ms,
            "art": art,
        }

    def remote_batch(self, events: list) -> dict:
        _load_remote().run_batch(events)
        return {"success": True, "output": ""}

    def remote_status(self) -> dict:
        return _load_remote().status()

    def daemons(self) -> list[dict]:
        return list_daemons()

    def logs(self, unit: str, lines: int = 120) -> str:
        return daemon_logs(unit, lines)

    def stop(self, unit: str) -> dict:
        return stop_daemon(unit)

    def transcribe(self, audio_bytes: bytes, ext: str = "m4a") -> str:
        from audio.stt import speech_to_text
        suffix = "." + re.sub(r"[^A-Za-z0-9]", "", ext or "m4a")[:8]
        fd, tmp_path = tempfile.mkstemp(prefix="harvis_mobile_stt_", suffix=suffix)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(audio_bytes)
            return speech_to_text(tmp_path) or ""
        finally:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    def tts(
        self,
        text: str,
        *,
        voice_id: str | None = None,
        model_id: str | None = None,
        api_key: str | None = None,
    ) -> bytes:
        import urllib.error
        import urllib.request

        key = (api_key or "").strip() or load_elevenlabs_api_key()
        if not key:
            raise PermissionError("ELEVENLABS_API_KEY not configured in ~/.tokens")
        voice = re.sub(r"[^A-Za-z0-9_-]", "", (voice_id or "").strip()) or DEFAULT_ELEVENLABS_VOICE_ID
        model = (model_id or "").strip() or DEFAULT_ELEVENLABS_MODEL_ID
        payload = json.dumps(
            {
                "text": text[:2500],
                "model_id": model,
                "voice_settings": {"stability": 0.0, "similarity_boost": 0.75},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128",
            data=payload,
            headers={
                "xi-api-key": key,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="ignore")[:240]
            raise RuntimeError(f"ElevenLabs HTTP {exc.code}: {detail}") from exc


def _resolve_user_path(raw_path: str, directory: str | None = None, *, root: Path | None = None) -> Path:
    if not raw_path or "\x00" in raw_path:
        raise ValueError("Invalid path")
    base = Path(directory).expanduser() if directory else Path.home()
    p = Path(raw_path).expanduser()
    if not p.is_absolute():
        p = base / p
    resolved = p.resolve()
    allowed_root = (root or Path.home()).resolve()
    try:
        resolved.relative_to(allowed_root)
    except ValueError as exc:
        raise ValueError("Path escapes allowed user directory") from exc
    return resolved


actions: DesktopActions = DesktopActions()


# ── HTTP layer ────────────────────────────────────────────────────────────────

STREAM_SNDBUF = 128 * 1024


class CompanionServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, *, state_file: Path | None = None, actions_obj: DesktopActions | None = None):
        super().__init__(addr, handler)
        self.state_file = state_file or state_path()
        self.actions = actions_obj or actions
        self.state_lock = threading.Lock()
        self.rate_lock = threading.Lock()
        self.pair_attempts: dict[str, list[float]] = {}

    def load(self) -> dict:
        return load_state(self.state_file)

    def save(self, state: dict) -> None:
        save_state(state, self.state_file)

    def check_rate(self, ip: str) -> bool:
        now = time.time()
        with self.rate_lock:
            attempts = [t for t in self.pair_attempts.get(ip, []) if now - t < PAIR_WINDOW_SECONDS]
            if len(attempts) >= PAIR_MAX_ATTEMPTS:
                self.pair_attempts[ip] = attempts
                return False
            attempts.append(now)
            self.pair_attempts[ip] = attempts
            return True


class CompanionHandler(BaseHTTPRequestHandler):
    server: CompanionServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"
    # MJPEG frames are written in many small chunks; without TCP_NODELAY
    # Nagle's algorithm can stall pointer/touch input replies behind buffered
    # video data on the LAN.
    disable_nagle_algorithm = True

    # ── helpers ──
    def log_message(self, fmt: str, *args) -> None:  # noqa: D401
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, code: int, obj: object) -> None:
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

    def _send_bytes(self, code: int, data: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self, *, max_bytes: int = MAX_BODY_BYTES) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > max_bytes:
            raise ValueError("Body too large")
        raw = self.rfile.read(length)
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("Invalid JSON body")
        if not isinstance(obj, dict):
            raise ValueError("JSON object expected")
        return obj

    def _authorized(self) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        token = header[7:].strip()
        if not token:
            return False
        state = self.server.load()
        for known in state.get("devices", {}):
            if hmac.compare_digest(token, known):
                return True
        return False

    def _require_auth(self) -> bool:
        if self._authorized():
            return True
        self._send_json(401, {"error": "Unauthorized. Pair this device with a companion code."})
        return False

    # ── routes ──
    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        if path == "/health":
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "harvis-mobile-companion",
                    "version": 1,
                    "elevenlabs": bool(load_elevenlabs_api_key()),
                },
            )
            return
        m = re.match(r"^/pair/([A-Za-z0-9_-]{8,64})$", path)
        if m:
            self._handle_pair_link(m.group(1))
            return
        if not self._require_auth():
            return
        acts = self.server.actions
        if path == "/companion/tts/status":
            self._send_json(
                200,
                {
                    "ok": True,
                    "configured": bool(load_elevenlabs_api_key()),
                    "default_voice_id": DEFAULT_ELEVENLABS_VOICE_ID,
                    "default_model_id": DEFAULT_ELEVENLABS_MODEL_ID,
                },
            )
            return
        if path == "/companion/stats":
            self._send_json(200, collect_stats())
            return
        if path == "/companion/daemons":
            self._send_json(200, {"data": acts.daemons()})
            return
        m = re.match(r"^/companion/daemons/([^/]+)/logs$", path)
        if m:
            unit = unquote(m.group(1))
            if not UNIT_RE.match(unit):
                self._send_json(400, {"error": "Invalid unit name"})
                return
            try:
                lines = int((query.get("lines") or ["120"])[0])
            except ValueError:
                lines = 120
            self._send_json(200, {"unit": unit, "logs": acts.logs(unit, lines)})
            return
        if path == "/companion/screenshot":
            try:
                res = acts.screenshot()
            except Exception as exc:
                self._send_json(500, {"error": f"Screenshot failed: {exc}"})
                return
            if not isinstance(res, dict) or not res.get("success"):
                err = res.get("error", "Screenshot failed") if isinstance(res, dict) else "Screenshot failed"
                self._send_json(500, {"error": err})
                return
            try:
                data = acts.read_file(res["path"])
            except (OSError, KeyError) as exc:
                self._send_json(500, {"error": f"Cannot read screenshot: {exc}"})
                return
            self._send_bytes(200, data, "image/png")
            return
        if path == "/companion/desktop/remote/status":
            try:
                self._send_json(200, acts.remote_status())
            except Exception as exc:
                self._send_json(500, {"error": f"Remote status failed: {exc}"})
            return
        if path == "/companion/desktop/stream":
            self._serve_stream(query)
            return
        if path == "/companion/desktop/media":
            self._send_json(200, acts.media_status())
            return
        if path == "/companion/desktop/art":
            data, content_type = _desktop_art_bytes()
            if not data:
                self._send_json(404, {"error": "No artwork"})
                return
            self._send_bytes(200, data, content_type)
            return
        if path == "/companion/vdesk/status":
            self._send_json(200, self._vdesk().status())
            return
        if path == "/companion/vdesk/stream":
            self._serve_vdesk_stream(query)
            return
        if path == "/companion/attachments":
            from brain.attachments import list_attachments
            try:
                limit = int((query.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            self._send_json(200, {"data": list_attachments(limit)})
            return
        if path == "/companion/attachments/resolve":
            from brain.attachments import find_attachment
            fp = (query.get("file_path") or [""])[0]
            ttl = (query.get("title") or [""])[0]
            rec = find_attachment(file_path=fp, title=ttl)
            if rec is None:
                self._send_json(404, {"error": "Attachment not found"})
                return
            self._send_json(200, {"attachment": rec})
            return
        m = re.match(r"^/companion/attachments/(att_[a-f0-9]{12})/view$", path)
        if m:
            self._serve_attachment_view(m.group(1), (query.get("entry") or [None])[0])
            return
        m = re.match(r"^/companion/attachments/(att_[a-f0-9]{12})/raw$", path)
        if m:
            self._serve_attachment_raw(m.group(1))
            return
        self._send_json(404, {"error": "Not found"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        limit = MAX_UPLOAD_BYTES if path in ("/companion/fs/write", "/companion/stt") else MAX_BODY_BYTES
        try:
            body = self._body(max_bytes=limit)
        except ValueError as exc:
            self._send_json(400, {"error": str(exc)})
            return
        if path == "/companion/pair":
            self._handle_pair(body)
            return
        if not self._require_auth():
            return
        acts = self.server.actions
        if path == "/companion/desktop/input":
            kind = str(body.get("type", "")).lower()
            try:
                if kind == "click":
                    res = acts.click(int(round(float(body.get("x", 0)))), int(round(float(body.get("y", 0)))))
                elif kind == "move":
                    res = acts.move_relative(int(round(float(body.get("dx", 0)))), int(round(float(body.get("dy", 0)))))
                elif kind == "type":
                    res = acts.type_text(str(body.get("text", "")))
                elif kind == "key":
                    res = acts.press_keys(str(body.get("key", "")))
                elif kind == "scroll":
                    res = acts.scroll(int(round(float(body.get("dy", 0)))))
                elif kind == "batch":
                    res = acts.remote_batch(body.get("events") or [])
                else:
                    self._send_json(400, {"error": f"Unknown input type: {kind}"})
                    return
            except (TypeError, ValueError):
                self._send_json(400, {"error": "Invalid input parameters"})
                return
            except Exception as exc:
                self._send_json(500, {"error": f"Input failed: {exc}"})
                return
            ok = bool(res.get("success")) if isinstance(res, dict) else True
            if not ok:
                self._send_json(500, {"error": (res or {}).get("error", "Input failed")})
                return
            self._send_json(200, {"ok": True, "output": (res or {}).get("output", "")})
            return
        if path == "/companion/desktop/volume":
            level = int(max(0, min(100, int(body.get("level", 50)))))
            res = acts.volume("set", level)
            self._send_json(200 if res.get("success", True) else 500, res)
            return
        if path == "/companion/desktop/brightness":
            level = int(max(0, min(100, int(body.get("level", 50)))))
            res = acts.brightness("set", level)
            self._send_json(200 if res.get("success", True) else 500, res)
            return
        if path == "/companion/desktop/media":
            action = str(body.get("action", "")).lower()
            if action not in ("play", "pause", "play_pause", "next", "previous", "stop", "mute", "unmute", "seek"):
                self._send_json(400, {"error": f"Unknown media action: {action}"})
                return
            if action == "seek":
                try:
                    pos_ms = max(0, int(round(float(body.get("position", 0)))))
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "Invalid seek position"})
                    return
                rc, out = _run(["playerctl", "position", f"{pos_ms / 1000:.3f}"], timeout=3)
                if rc != 0:
                    self._send_json(500, {"error": out.strip() or "Seek failed"})
                    return
                self._send_json(200, {"success": True, "output": f"Seeked to {pos_ms / 1000:.1f}s."})
                return
            if action == "mute":
                res = acts.volume("mute")
            elif action == "unmute":
                res = acts.volume("unmute")
            else:
                res = acts.media(action)
            self._send_json(200 if res.get("success", True) else 500, res)
            return
        m = re.match(r"^/companion/daemons/([^/]+)/kill$", path)
        if m:
            unit = unquote(m.group(1))
            with self.server.state_lock:
                res = acts.stop(unit)
            if res.get("ok"):
                self._send_json(200, res)
            elif res.get("error") == "Invalid unit name":
                self._send_json(400, res)
            elif res.get("error") == "Unit is not a HARVIS service":
                self._send_json(403, res)
            else:
                self._send_json(500, res)
            return
        if path == "/companion/fs/write":
            raw_path = str(body.get("path", "")).strip()
            directory = body.get("directory")
            encoding = str(body.get("encoding", "utf-8")).lower()
            content = body.get("content", "")
            if not isinstance(content, str):
                self._send_json(400, {"error": "content must be a string"})
                return
            try:
                root_override = getattr(self.server, "fs_root", None)
                target = _resolve_user_path(raw_path, str(directory) if directory else None, root=root_override)
                if encoding == "base64":
                    raw_bytes = base64.b64decode(content, validate=True)
                elif encoding in ("utf-8", "utf8", "text"):
                    raw_bytes = content.encode("utf-8")
                else:
                    self._send_json(400, {"error": f"Unsupported encoding: {encoding}"})
                    return
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(f".{target.name}.{secrets.token_hex(4)}.tmp")
                tmp.write_bytes(raw_bytes)
                tmp.replace(target)
                self._send_json(200, {"ok": True, "path": str(target), "bytes": len(raw_bytes)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": f"Write failed: {exc}"})
            return
        if path == "/companion/fs/mkdir":
            raw_path = str(body.get("path", "")).strip()
            directory = body.get("directory")
            try:
                root_override = getattr(self.server, "fs_root", None)
                target = _resolve_user_path(raw_path, str(directory) if directory else None, root=root_override)
                target.mkdir(parents=True, exist_ok=True)
                self._send_json(200, {"ok": True, "path": str(target)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": f"Mkdir failed: {exc}"})
            return
        if path == "/companion/fs/delete":
            raw_path = str(body.get("path", "")).strip()
            directory = body.get("directory")
            try:
                root_override = Path(getattr(self.server, "fs_root", None) or Path.home()).resolve()
                target = _resolve_user_path(raw_path, str(directory) if directory else None, root=root_override)
                if target == root_override or target == PROJECT_ROOT.resolve():
                    self._send_json(403, {"error": "Refusing to delete protected root directory"})
                    return
                if not target.exists():
                    self._send_json(404, {"error": "Path not found"})
                    return
                if target.is_dir():
                    shutil.rmtree(target)
                else:
                    target.unlink()
                self._send_json(200, {"ok": True, "path": str(target)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                self._send_json(500, {"error": f"Delete failed: {exc}"})
            return
        if path == "/companion/stt":
            audio_b64 = body.get("audio", "")
            ext = str(body.get("ext", "m4a"))
            if not isinstance(audio_b64, str) or not audio_b64.strip():
                self._send_json(400, {"error": "audio (base64) is required"})
                return
            try:
                raw_bytes = base64.b64decode(audio_b64, validate=True)
                text = acts.transcribe(raw_bytes, ext=ext)
                self._send_json(200, {"ok": True, "text": text})
            except ValueError as exc:
                self._send_json(400, {"error": f"Invalid base64 audio: {exc}"})
            except Exception as exc:
                self._send_json(500, {"error": f"Transcription failed: {exc}"})
            return
        if path == "/companion/tts":
            text = body.get("text", "")
            voice_id = str(body.get("voice_id") or DEFAULT_ELEVENLABS_VOICE_ID)
            model_id = str(body.get("model_id") or DEFAULT_ELEVENLABS_MODEL_ID)
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"error": "text is required"})
                return
            try:
                audio = acts.tts(text.strip(), voice_id=voice_id, model_id=model_id)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "audio": base64.b64encode(audio).decode("ascii"),
                        "mime": "audio/mpeg",
                        "voice_id": voice_id,
                        "model_id": model_id,
                    },
                )
            except PermissionError as exc:
                self._send_json(503, {"error": str(exc)})
            except Exception as exc:
                self._send_json(502, {"error": f"TTS failed: {exc}"})
            return
        if path == "/companion/vdesk/mode":
            mode = str(body.get("mode", "")).strip().lower()
            try:
                new_mode = self._vdesk().set_mode(mode)
            except Exception as exc:  # noqa: BLE001
                self._send_json(400, {"error": str(exc)})
                return
            self._send_json(200, {"ok": True, "mode": new_mode})
            return
        if path == "/companion/vdesk/input":
            if self._vdesk().mode != "interactive":
                self._send_json(403, {"error": "read_only mode: take control first"})
                return
            try:
                res = self._vdesk().input(body.get("events") or [])
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"Input failed: {exc}"})
                return
            self._send_json(200, res)
            return
        if path == "/companion/vdesk/open":
            try:
                res = self._vdesk().open_app(str(body.get("app", "chrome")), str(body.get("url", "")))
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"Open failed: {exc}"})
                return
            self._send_json(200, res)
            return
        m = re.match(r"^/companion/attachments/(att_[a-f0-9]{12})/action$", path)
        if m:
            from brain.attachments import AttachmentError, dispatch_action
            try:
                res = dispatch_action(m.group(1), int(body.get("index", -1)), bool(body.get("confirm", False)))
            except AttachmentError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            except Exception as exc:  # noqa: BLE001
                self._send_json(500, {"error": f"Action failed: {exc}"})
                return
            self._send_json(200 if res.get("ok") or res.get("needs_confirm") else 400, res)
            return
        self._send_json(404, {"error": "Not found"})

    def _vdesk(self):
        from brain.virtual_desktop import get_vdesk
        return get_vdesk()

    def _limit_stream_buffer(self) -> None:
        """Keep only a frame or two queued for a live view.

        The kernel otherwise buffers megabytes on a slow link, and the phone
        shows the desktop seconds late. With a small buffer the write blocks and
        the next frame sent is the newest one.
        """
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, STREAM_SNDBUF)

    def _serve_vdesk_stream(self, query: dict) -> None:
        """MJPEG live view of the isolated virtual desktop."""
        def qint(name: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int((query.get(name) or [default])[0])))
            except (TypeError, ValueError):
                return default

        quality = qint("q", 55, 20, 90)
        fps = qint("fps", 10, 1, 20)
        try:
            vd = self._vdesk()
            vd.open_stream(0, quality, fps)
        except Exception as exc:  # noqa: BLE001
            self._send_json(503, {"error": f"Virtual desktop unavailable: {exc}"})
            return
        try:
            self._limit_stream_buffer()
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
                if not frame:
                    continue
                head = b"--harvisframe\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                self.wfile.write(head + frame + b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            vd.close_stream()

    def _serve_attachment_view(self, att_id: str, entry: str | None) -> None:
        from brain.attachments import AttachmentError, get_attachment
        from brain.viewer_handlers import build_view
        try:
            record = get_attachment(att_id)
            payload = build_view(record, entry=entry)
        except AttachmentError as exc:
            self._send_json(403 if "refused" in str(exc) else 404, {"error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"Viewer failed: {exc}"})
            return
        self._send_json(200, payload)

    def _serve_attachment_raw(self, att_id: str) -> None:
        from brain.attachments import AttachmentError, get_attachment
        from brain.viewer_handlers import read_raw
        try:
            record = get_attachment(att_id)
            data, content_type = read_raw(record)
        except AttachmentError as exc:
            self._send_json(403 if "refused" in str(exc) else 404, {"error": str(exc)})
            return
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"Raw read failed: {exc}"})
            return
        if record.get("kind") == "html":
            content_type = "text/html; charset=utf-8"
        self._send_bytes(200, data, content_type)

    def _serve_stream(self, query: dict) -> None:
        """MJPEG live view of the desktop (multipart/x-mixed-replace)."""

        def qint(name: str, default: int, lo: int, hi: int) -> int:
            try:
                return max(lo, min(hi, int((query.get(name) or [default])[0])))
            except (TypeError, ValueError):
                return default

        width = qint("w", 1280, 320, 2560)
        quality = qint("q", 55, 20, 95)
        fps = qint("fps", 15, 1, 30)
        try:
            remote = _load_remote()
            remote.open_stream(width, quality, fps)
        except Exception as exc:
            self._send_json(503, {"error": f"Remote view unavailable: {exc}"})
            return
        try:
            self._limit_stream_buffer()
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=harvisframe")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            seq, idle = 0, 0
            while True:
                new_seq, frame = remote.wait_frame(seq, 2.0)
                if new_seq == seq:
                    idle += 1
                    if idle < 5:
                        continue
                    idle = 0  # static screen: resend the last frame so a dead peer is noticed
                else:
                    seq, idle = new_seq, 0
                if not frame:
                    continue
                head = b"--harvisframe\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(frame)).encode() + b"\r\n\r\n"
                self.wfile.write(head + frame + b"\r\n")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            remote.close_stream()

    def _handle_pair(self, body: dict) -> None:
        ip = self.client_address[0] if self.client_address else "unknown"
        if not self.server.check_rate(ip):
            self._send_json(429, {"error": "Too many pairing attempts. Wait a minute and try again."})
            return
        code = str(body.get("code", "")).strip()
        device = str(body.get("device", "phone")).strip()[:80] or "phone"
        if not re.fullmatch(r"\d{6}", code):
            self._send_json(400, {"error": "Pairing code must be 6 digits"})
            return
        with self.server.state_lock:
            state = self.server.load()
            info = state.get("codes", {}).get(code)
            if not info:
                self.server.save(state)
                self._send_json(404, {"error": "Pairing code is invalid or expired"})
                return
            if float(info.get("expires", 0)) < time.time():
                state["codes"].pop(code, None)
                self.server.save(state)
                self._send_json(401, {"error": "Pairing code expired"})
                return
            token = secrets.token_urlsafe(32)
            state.setdefault("devices", {})[token] = {
                "device": device,
                "paired_at": datetime.now(timezone.utc).isoformat(),
                "ip": ip,
            }
            state["codes"].pop(code, None)
            self.server.save(state)
        self._send_json(200, {"token": token, "device": device})

    # ── click-to-pair link ────────────────────────────────────────────────
    def _handle_pair_link(self, token: str) -> None:
        """One-tap pairing URL (sent as a Telegram inline button).

        Mints a fresh OpenCode pairing code + companion code (reusing recent
        unredeemed codes for rapid double-opens/pre-fetches), then renders a
        mobile-friendly bounce page with a `harvis://pair?...` deep link.
        Links live for `LINK_TTL_SECONDS` (15 min) and up to 10 opens so
        link previews or switching to Chrome never burns the link.
        """
        now = time.time()
        with self.server.state_lock:
            state = self.server.load()
            prune_links(state, now)
            info = state.get("links", {}).get(token)
            if not info:
                self.server.save(state)
                self._send_pair_page(failed="This pairing link is invalid or expired.")
                return
            if float(info.get("expires", 0)) < now:
                state.get("links", {}).pop(token, None)
                self.server.save(state)
                self._send_pair_page(failed="This pairing link has expired.")
                return
            opens = int(info.get("opens", 0))
            if opens >= 10:
                state.get("links", {}).pop(token, None)
                self.server.save(state)
                self._send_pair_page(failed="This pairing link reached its open limit. Request a fresh one.")
                return
            desktop_url = str(info.get("desktop_url") or "")
            companion_url = str(info.get("companion_url") or "")
            info["opens"] = opens + 1

            # Reuse recently minted codes within 60s if still valid so Telegram
            # link-preview pre-fetches or switching to Chrome keeps working.
            comp_code = str(info.get("cached_comp_code") or "")
            oc_code = str(info.get("cached_oc_code") or "")
            cached_at = float(info.get("cached_at") or 0)
            codes = state.get("codes", {})
            if (
                not comp_code
                or not oc_code
                or (now - cached_at) > 60
                or comp_code not in codes
                or float(codes[comp_code].get("expires", 0)) < now
            ):
                comp_code = create_pair_code(state)
                info["cached_comp_code"] = comp_code
                info["cached_at"] = now
                oc_code = ""
            self.server.save(state)

        if not oc_code:
            oc_code, oc_err = _local_opencode_pair_code()
            if not oc_code:
                self._send_pair_page(
                    failed=f"Could not create an OpenCode pairing code on the desktop ({oc_err}).",
                    desktop_url=desktop_url,
                    companion_url=companion_url,
                    companion_code=comp_code,
                )
                return
            with self.server.state_lock:
                state = self.server.load()
                if token in state.get("links", {}):
                    state["links"][token]["cached_oc_code"] = oc_code
                    state["links"][token]["cached_at"] = time.time()
                    self.server.save(state)

        self._send_pair_page(
            desktop_url=desktop_url,
            companion_url=companion_url,
            opencode_code=oc_code,
            companion_code=comp_code,
        )

    def _send_pair_page(self, *, failed: str = "", desktop_url: str = "", companion_url: str = "",
                        opencode_code: str = "", companion_code: str = "") -> None:
        if failed:
            html = _pair_page_error(failed, desktop_url, companion_url, companion_code)
        else:
            html = _pair_page_ok(desktop_url, companion_url, opencode_code, companion_code)
        self._send_bytes(200, html.encode("utf-8"), "text/html; charset=utf-8")



def _local_opencode_pair_code() -> tuple[str, str]:
    """Ask the local OpenCode service (127.0.0.1) for a fresh pairing code."""
    svc = state_dir() / "tui" / "service.json"
    port, password = 18791, ""
    try:
        data = json.loads(svc.read_text(encoding="utf-8"))
        port = int(data.get("port") or port)
        password = str(data.get("password") or "")
    except (OSError, ValueError, TypeError):
        pass
    auth = base64.b64encode(f"opencode:{password}".encode()).decode()
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/pair",
        data=b"",
        method="POST",
        headers={"Authorization": f"Basic {auth}", "accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=6) as resp:
            obj = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001
        return "", str(exc)
    code = str(obj.get("code") or "")
    return (code, "" if code else "pair response had no code")


_PAIR_PAGE_CSS = """
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
 background:#0b0e14;color:#e6edf3;font:15px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;padding:24px}
.card{max-width:420px;width:100%;background:#131822;border:1px solid #232b3a;border-radius:16px;padding:22px;text-align:center}
h1{font-size:18px;margin:0 0 8px}
p{color:#9aa7b8;font-size:13.5px;margin:0 0 16px}
a.btn{display:block;padding:14px;border-radius:12px;background:#2f81f7;color:#fff;text-decoration:none;font-weight:700;margin-bottom:10px}
a.btn.alt{background:#1f2634;color:#e6edf3;border:1px solid #2c3648}
code{font-family:ui-monospace,monospace;font-size:12.5px;color:#7ee787;word-break:break-all}
.row{margin:10px 0;font-size:12.5px;color:#9aa7b8}
"""


def _pair_page_ok(desktop_url: str, companion_url: str, opencode_code: str, companion_code: str) -> str:
    q = {"url": desktop_url, "code": opencode_code}
    if companion_url:
        q["companion"] = companion_url
        q["ccode"] = companion_code
    query = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in q.items())
    deep = f"harvis://pair?{query}"
    intent = (
        "intent://pair?"
        + query
        + "#Intent;scheme=harvis;package=com.example.harvis_mobile;end"
    )
    esc_deep = html_escape(deep, quote=True)
    esc_intent = html_escape(intent, quote=True)
    esc_oc = html_escape(opencode_code)
    esc_comp = html_escape(companion_code)
    esc_url = html_escape(desktop_url)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HARVIS pairing</title><style>{_PAIR_PAGE_CSS}
.copy-btn{{background:#212836;color:#e6edf3;border:1px solid #303a4f;border-radius:8px;padding:6px 10px;font-size:12px;margin-left:8px;cursor:pointer}}
.hint{{font-size:12px;color:#8b98a9;margin:10px 0 14px;line-height:1.4}}
.steps{{text-align:left;font-size:12.5px;color:#9aa7b8;line-height:1.5;margin:10px 0 14px}}
</style></head><body>
<div class="card">
<h1>Open HARVIS Mobile</h1>
<p>Pairing credentials are ready. Open HARVIS to connect.</p>
<a class="btn" id="openIntent" href="{esc_intent}">Open HARVIS App</a>
<a class="btn alt" id="openDeep" href="{esc_deep}">Open via harvis:// link</a>
<div class="hint" id="browserHint">If the button does not open the app, use your browser menu (<b>&#8942; &rarr; Open in browser</b>) and try again.</div>
<div class="hint">Using a cloned Telegram (Dual apps)? It cannot open HARVIS. Tap <b>Copy pairing link</b> below, then <b>Paste link</b> in HARVIS.</div>
<div class="hint" id="tgHint" style="display:none">Telegram's in-app browser blocks app links. Tap <b>&#8942; &rarr; Open in browser</b>, or tap <b>Copy pairing link</b> below, open HARVIS, and tap <b>Paste link</b> on the pairing screen.</div>
<div class="row">Desktop: <code>{esc_url}</code><button class="copy-btn" onclick="cp({json.dumps(desktop_url)}, this)">Copy</button></div>
<div class="row">OpenCode code: <code>{esc_oc}</code><button class="copy-btn" onclick="cp({json.dumps(opencode_code)}, this)">Copy</button></div>
<div class="row">Companion URL: <code>{html_escape(companion_url)}</code><button class="copy-btn" onclick="cp({json.dumps(companion_url)}, this)">Copy</button></div>
<div class="row">Companion code: <code>{esc_comp}</code><button class="copy-btn" onclick="cp({json.dumps(companion_code)}, this)">Copy</button></div>
<div class="row"><button class="copy-btn" style="width:100%;margin:6px 0 0;padding:10px" onclick="cp({json.dumps(deep)}, this)">Copy pairing link</button></div>
</div>
<script>
function cp(text, btn) {{
  var done = function() {{ var old = btn.textContent; btn.textContent = "Copied"; setTimeout(function() {{ btn.textContent = old; }}, 1400); }};
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).then(done, function() {{ fallbackCopy(text); done(); }});
  }} else {{ fallbackCopy(text); done(); }}
}}
function fallbackCopy(text) {{
  var ta = document.createElement("textarea");
  ta.value = text; document.body.appendChild(ta); ta.select();
  try {{ document.execCommand("copy"); }} catch (e) {{}}
  document.body.removeChild(ta);
}}
(function() {{
  var ua = (navigator.userAgent || "").toLowerCase();
  var inApp = ua.indexOf("telegram") >= 0 || (ua.indexOf("android") >= 0 && ua.indexOf("; wv") >= 0);
  if (inApp) {{
    var tg = document.getElementById("tgHint");
    if (tg) tg.style.display = "block";
    var bh = document.getElementById("browserHint");
    if (bh) bh.style.display = "none";
  }}
}})();
</script>
</body></html>"""


def _pair_page_error(failed: str, desktop_url: str, companion_url: str, companion_code: str) -> str:
    extra = ""
    if desktop_url or companion_code:
        extra = (
            f'<div class="row">Desktop: <code>{html_escape(desktop_url)}</code></div>'
            f'<div class="row">Companion URL: <code>{html_escape(companion_url)}</code></div>'
            f'<div class="row">Companion code: <code>{html_escape(companion_code)}</code></div>'
        )
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HARVIS pairing</title><style>{_PAIR_PAGE_CSS}</style></head><body>
<div class="card">
<h1>Pairing link problem</h1>
<p>{html_escape(failed)}</p>
{extra}
<p style="margin-top:16px">Ask HARVIS on Telegram for a fresh pairing link.</p>
</div></body></html>"""


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, *, state_file: Path | None = None, actions_obj: DesktopActions | None = None) -> CompanionServer:
    return CompanionServer((host, port), CompanionHandler, state_file=state_file, actions_obj=actions_obj)


def serve(host: str, port: int) -> None:
    server = make_server(host, port)
    LOG.info("HARVIS companion listening on http://%s:%d (state: %s)", host, port, server.state_file)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HARVIS desktop companion for HARVIS Mobile")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--pair-code", action="store_true", help="Create a 6-digit pairing code and exit")
    parser.add_argument("--status", action="store_true", help="Show paired devices and exit")
    parser.add_argument("--revoke", metavar="DEVICE", help="Revoke device tokens matching this device name and exit")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.pair_code:
        state = load_state()
        code = create_pair_code(state)
        save_state(state)
        print(f"Companion pairing code: {code} (valid {CODE_TTL_SECONDS // 60} minutes)")
        print(f"Companion URL: http://{args.host}:{args.port}")
        return 0
    if args.status:
        state = load_state()
        prune_codes(state)
        devices = state.get("devices", {})
        if not devices:
            print("No paired devices.")
        for info in devices.values():
            print(f"- {info.get('device', 'phone')} paired {info.get('paired_at', '?')} from {info.get('ip', '?')}")
        print(f"Pending codes: {len(state.get('codes', {}))}")
        return 0
    if args.revoke:
        state = load_state()
        doomed = [t for t, info in state.get("devices", {}).items() if info.get("device") == args.revoke]
        for t in doomed:
            state["devices"].pop(t, None)
        save_state(state)
        print(f"Revoked {len(doomed)} device(s) named '{args.revoke}'.")
        return 0
    if not shutil.which("systemctl"):
        LOG.warning("systemctl not found; daemon listing will be empty")
    serve(args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
