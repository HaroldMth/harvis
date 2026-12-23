"""HARVIS Mobile pairing helper.

Creates both pairing credentials in one call:
  * an OpenCode pairing code from the desktop server (127.0.0.1:18791)
  * a companion 6-digit code (~/.harvis/companion.json)
and writes a scannable pairing QR image for HARVIS Mobile.
It also sets `adb reverse` on connected phones that have the app installed,
so the phone can reach the desktop at http://127.0.0.1:18791.
"""

from __future__ import annotations

import base64
import json
import shutil
import socket
import subprocess
import urllib.request
from pathlib import Path
from urllib.parse import quote

PLUGIN_SCHEMA = {
    "name": "mobile_pairing",
    "description": (
        "Generate fresh HARVIS Mobile pairing credentials and a scannable pairing QR image. "
        "Use this whenever Harold asks for a pairing QR, an OpenCode pairing code, a companion code, "
        "or says HARVIS Mobile cannot reach the desktop. It creates both codes, sets adb reverse "
        "for connected phones with the app, and writes the QR image. No arguments are needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
    },
}

APP_PACKAGE = "com.example.harvis_mobile"
MOBILE_PORTS = (18791, 18792)
LAN_RELAY_PORT = 18801  # socat 0.0.0.0:18801 -> 127.0.0.1:18791 (harvis-lan-relay.service)
QR_FILENAME = "harvis_pairing_qr.png"


def _lan_ip() -> str:
    """Return this machine's LAN IPv4 address, or an empty string."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return ""


def _lan_relay_up(ip: str) -> bool:
    if not ip:
        return False
    try:
        with socket.create_connection((ip, LAN_RELAY_PORT), timeout=0.6):
            return True
    except OSError:
        return False


def _run(cmd: list[str], timeout: float = 8.0) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except FileNotFoundError:
        return 127, f"{cmd[0]} not installed"
    except subprocess.TimeoutExpired:
        return 124, f"{cmd[0]} timed out"


def _service_info() -> tuple[int, str]:
    path = Path.home() / ".harvis" / "tui" / "service.json"
    port, password = 18791, ""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        port = int(data.get("port") or port)
        password = str(data.get("password") or "")
    except (OSError, ValueError, TypeError):
        pass
    return port, password


def _opencode_pair_code(port: int, password: str) -> tuple[str | None, int, str]:
    url = f"http://127.0.0.1:{port}/api/pair"
    auth = base64.b64encode(f"opencode:{password}".encode()).decode()
    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={"Authorization": f"Basic {auth}", "accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=6) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception as exc:  # noqa: BLE001 - report the desktop state in the result
        return None, 0, str(exc)
    code = str(data.get("code") or "")
    if not code:
        return None, 0, "pair response had no code"
    ttl = int(data.get("expires_in") or 300)
    return code, ttl, ""


def _companion_pair_code() -> tuple[str | None, int, str]:
    try:
        from brain import mobile_companion as mc

        state = mc.load_state()
        code = mc.create_pair_code(state)
        mc.save_state(state)
        return code, int(mc.CODE_TTL_SECONDS), ""
    except Exception as exc:  # noqa: BLE001
        return None, 0, str(exc)


def _adb_reverse() -> list[str]:
    """Set adb reverse on phones that have HARVIS Mobile installed."""
    adb = shutil.which("adb") or ("/usr/bin/adb" if Path("/usr/bin/adb").exists() else "")
    if not adb:
        return ["adb not found; run `adb reverse tcp:18791 tcp:18791` manually"]
    rc, out = _run([adb, "devices"], timeout=6)
    if rc != 0:
        return [f"adb devices failed: {out.strip()[:120]}"]
    serials = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            serials.append(parts[0])
    if not serials:
        return ["no adb device connected; reverse rules not set"]
    notes = []
    phones_found = 0
    for serial in serials:
        rc_pkg, pkgs = _run([adb, "-s", serial, "shell", "pm", "list", "packages", APP_PACKAGE], timeout=6)
        if rc_pkg != 0 or APP_PACKAGE not in pkgs:
            continue
        phones_found += 1
        rc_model, model = _run([adb, "-s", serial, "shell", "getprop", "ro.product.model"], timeout=5)
        label = (model.strip() if rc_model == 0 else "") or serial
        failed = False
        for port in MOBILE_PORTS:
            rc_rev, _ = _run([adb, "-s", serial, "reverse", f"tcp:{port}", f"tcp:{port}"], timeout=6)
            if rc_rev != 0:
                failed = True
        notes.append(f"{label}: reverse {'failed' if failed else 'active'} on 18791, 18792")
    if not phones_found:
        return ["no connected phone has HARVIS Mobile installed; reverse rules not set"]
    return notes


def _make_qr(server_url: str, code: str) -> tuple[Path | None, str]:
    qr_path = Path(__file__).resolve().parents[2] / QR_FILENAME
    payload = f"harvis://pair?url={quote(server_url, safe='')}&code={quote(code, safe='')}"
    qrencode = shutil.which("qrencode")
    if not qrencode:
        return None, "qrencode not installed"
    rc, out = _run([qrencode, "-o", str(qr_path), "-s", "10", "-m", "3", payload], timeout=6)
    if rc != 0:
        return None, out.strip()[:160] or "qrencode failed"
    return qr_path, ""


def handler(args) -> dict:
    port, password = _service_info()
    lan_ip = _lan_ip()
    use_lan = _lan_relay_up(lan_ip)
    server_url = f"http://{lan_ip}:{LAN_RELAY_PORT}" if use_lan else f"http://127.0.0.1:{port}"
    companion_url = f"http://{lan_ip}:18792" if use_lan else "http://127.0.0.1:18792"

    oc_code, oc_ttl, oc_err = _opencode_pair_code(port, password)
    comp_code, comp_ttl, comp_err = _companion_pair_code()
    reverse_notes = _adb_reverse()

    qr_path = None
    qr_err = ""
    if oc_code:
        qr_path, qr_err = _make_qr(server_url, oc_code)

    lines = ["HARVIS Mobile pairing"]
    if oc_code:
        lines.append(f"OpenCode pairing code: {oc_code} (valid {max(1, oc_ttl // 60)} min)")
        lines.append(f"Desktop URL: {server_url}" + (" (Wi-Fi LAN, no adb needed)" if use_lan else ""))
    else:
        lines.append(f"OpenCode pairing code: FAILED ({oc_err})")
    if comp_code:
        lines.append(f"Companion pairing code: {comp_code} (valid {max(1, comp_ttl // 60)} min)")
        lines.append(f"Companion URL: {companion_url}")
    else:
        lines.append(f"Companion pairing code: FAILED ({comp_err})")
    if qr_path:
        lines.append(f"QR image: {qr_path}")
    elif oc_code:
        lines.append(f"QR image: FAILED ({qr_err})")
    lines.append("Phone connection: " + "; ".join(reverse_notes))
    if use_lan:
        lines.append(f"LAN mode active: phone and desktop must be on the same Wi-Fi (desktop {lan_ip}).")
    else:
        lines.append("LAN mode not active: start harvis-lan-relay or connect the phone to adb.")
    if oc_code and qr_path:
        lines.append("Scan the QR in HARVIS Mobile, or enter the URL and OpenCode code by hand.")
    lines.append("Codes expire quickly; call mobile_pairing again for fresh ones.")

    ok = bool(oc_code or comp_code)
    result = {"success": ok, "output": "\n".join(lines)}
    if not ok:
        result["error"] = "Could not create any pairing code"
    return result
