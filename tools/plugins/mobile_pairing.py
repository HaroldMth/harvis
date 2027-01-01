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
import os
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
        "Use this whenever the user asks for a pairing QR, an OpenCode pairing code, a companion code, "
        "or says HARVIS Mobile cannot reach the desktop. It creates both codes, sets adb reverse "
        "for connected phones with the app, and writes the QR image. No arguments are needed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "mode": {
                "type": "string",
                "enum": ["auto", "tailscale", "lan"],
                "description": (
                    "Connection route baked into the QR URL. 'auto' (default) uses Tailscale "
                    "when an Android/iOS peer is online on the tailnet, otherwise the home Wi-Fi LAN. "
                    "'tailscale' forces the remote Tailscale URL; 'lan' forces the Wi-Fi LAN URL."
                ),
            }
        },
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


def _tailscale_info() -> dict:
    """Return Tailscale state: local Tailscale IPv4, Running flag, mobile peer online."""
    info = {"ip": "", "active": False, "mobile_online": False}
    ts = shutil.which("tailscale")
    if not ts:
        return info
    rc, out = _run([ts, "status", "--json"], timeout=5)
    if rc != 0:
        return info
    try:
        data = json.loads(out or "{}")
    except ValueError:
        return info
    if data.get("BackendState") != "Running":
        return info
    info["active"] = True
    for addr in (data.get("Self") or {}).get("TailscaleIPs") or []:
        if addr and ":" not in addr:
            info["ip"] = addr
            break
    for peer in (data.get("Peer") or {}).values():
        if peer.get("Online") and str(peer.get("OS", "")).lower() in ("android", "ios"):
            info["mobile_online"] = True
    return info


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


def _pair_link(desktop_url: str, companion_url: str) -> tuple[str | None, int, str]:
    """Create a single-use click-to-pair token stored by the companion."""
    try:
        from brain import mobile_companion as mc

        state = mc.load_state()
        token = mc.create_pair_link(state, desktop_url=desktop_url, companion_url=companion_url)
        mc.save_state(state)
        return token, int(mc.LINK_TTL_SECONDS), ""
    except Exception as exc:  # noqa: BLE001
        return None, 0, str(exc)


def _tg_send_button(text: str, button_label: str, button_url: str) -> str:
    """Send a Telegram message with a single inline URL button. Returns an error string or ''."""
    token = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("TELEGRAM") or ""
    if not token:
        try:
            from config import TELEGRAM_BOT_TOKEN as cfg_token
            token = cfg_token or ""
        except Exception:  # noqa: BLE001
            token = ""
    if not token:
        return "TELEGRAM_BOT_TOKEN not configured"
    try:
        from config import TELEGRAM_ALLOWED_USERS
    except Exception:  # noqa: BLE001
        TELEGRAM_ALLOWED_USERS = []
    chat_ids = list(TELEGRAM_ALLOWED_USERS or [])
    env_chat = os.getenv("HARVIS_TELEGRAM_CHAT", "").strip()
    if env_chat:
        try:
            chat_ids = [int(env_chat)]
        except ValueError:
            pass
    if not chat_ids:
        return "no Telegram chat configured"
    payload = {
        "chat_id": chat_ids[0],
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": {"inline_keyboard": [[{"text": button_label, "url": button_url}]]},
    }
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=12) as resp:
            obj = json.loads(resp.read().decode("utf-8") or "{}")
        if obj.get("ok"):
            return ""
        return str(obj.get("description") or "Telegram rejected the message")
    except Exception as exc:  # noqa: BLE001
        return str(exc)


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


def _make_qr(server_url: str, code: str, companion_url: str = "", companion_code: str = "") -> tuple[Path | None, str]:
    qr_path = Path(__file__).resolve().parents[2] / QR_FILENAME
    payload = f"harvis://pair?url={quote(server_url, safe='')}&code={quote(code, safe='')}"
    if companion_url and companion_code:
        payload += f"&companion={quote(companion_url, safe='')}&ccode={quote(companion_code, safe='')}"
    qrencode = shutil.which("qrencode")
    if not qrencode:
        return None, "qrencode not installed"
    rc, out = _run([qrencode, "-o", str(qr_path), "-s", "10", "-m", "3", payload], timeout=6)
    if rc != 0:
        return None, out.strip()[:160] or "qrencode failed"
    return qr_path, ""


def handler(args) -> dict:
    args = args or {}
    mode = str(args.get("mode") or "auto").lower()
    if mode not in ("auto", "tailscale", "lan"):
        mode = "auto"
    port, password = _service_info()
    lan_ip = _lan_ip()
    lan_relay = _lan_relay_up(lan_ip)
    ts = _tailscale_info()
    use_tailscale = False
    if ts["ip"] and ts["active"]:
        if mode == "tailscale":
            use_tailscale = True
        elif mode == "auto" and ts["mobile_online"]:
            use_tailscale = True
        elif mode == "auto" and not lan_relay:
            use_tailscale = True
    use_lan = (not use_tailscale) and lan_relay and mode != "tailscale"
    if use_tailscale:
        server_url = f"http://{ts['ip']}:{LAN_RELAY_PORT}"
        companion_url = f"http://{ts['ip']}:18792"
    elif use_lan:
        server_url = f"http://{lan_ip}:{LAN_RELAY_PORT}"
        companion_url = f"http://{lan_ip}:18792"
    else:
        server_url = f"http://127.0.0.1:{port}"
        companion_url = "http://127.0.0.1:18792"

    oc_code, oc_ttl, oc_err = _opencode_pair_code(port, password)
    comp_code, comp_ttl, comp_err = _companion_pair_code()
    reverse_notes = _adb_reverse()

    # click-to-pair link: reachable over the same route the QR uses
    pair_base = server_url.rsplit(":", 1)[0]
    link_token, link_ttl, link_err = (None, 0, "no companion url")
    pair_link = ""
    if companion_url:
        link_token, link_ttl, link_err = _pair_link(server_url, companion_url)
        if link_token:
            pair_link = f"{companion_url.rstrip('/')}/pair/{link_token}"

    button_note = ""
    if pair_link:
        button_note = _tg_send_button(
            "<b>HARVIS Mobile pairing</b>\nTap the button to pair this phone in one step.",
            "Click to pair",
            pair_link,
        )

    qr_path = None
    qr_err = ""
    if oc_code:
        qr_path, qr_err = _make_qr(server_url, oc_code, companion_url, comp_code or "")

    lines = ["HARVIS Mobile pairing"]
    if oc_code:
        lines.append(f"OpenCode pairing code: {oc_code} (valid {max(1, oc_ttl // 60)} min)")
        if use_tailscale:
            lines.append(f"Desktop URL: {server_url} (Tailscale tailnet, works away from home)")
        else:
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
    if use_tailscale:
        lines.append(
            f"Tailscale mode active: phone must have the Tailscale app connected "
            f"(desktop tailnet IP {ts['ip']}). Works from any network."
        )
    elif use_lan:
        lines.append(f"LAN mode active: phone and desktop must be on the same Wi-Fi (desktop {lan_ip}).")
    else:
        lines.append("LAN mode not active: start harvis-lan-relay or connect the phone to adb.")
    if ts["active"] and not ts["mobile_online"]:
        lines.append("Tailscale running but no phone peer is online — open the Tailscale app on the phone and turn it on for remote QR.")
    if oc_code and qr_path:
        lines.append("Scan the QR in HARVIS Mobile, or enter the URL and OpenCode code by hand.")
    if pair_link:
        lines.append(f"Click-to-pair button sent to Telegram: {pair_link} (valid {max(1, link_ttl // 60)} min)")
        if button_note:
            lines.append(f"Telegram button FAILED: {button_note}")
    elif link_err:
        lines.append(f"Click-to-pair link: not created ({link_err})")
    lines.append("Codes expire quickly; call mobile_pairing again for fresh ones.")

    ok = bool(oc_code or comp_code)
    result = {"success": ok, "output": "\n".join(lines)}
    if not ok:
        result["error"] = "Could not create any pairing code"
    return result
