"""MCP-facing tools for the isolated virtual desktop and attachment cards."""

from __future__ import annotations

import json
import logging
import os

LOG = logging.getLogger("harvis.vdesk_tools")


def _vdesk():
    from brain.virtual_desktop import get_vdesk

    return get_vdesk()


def vdesk_status(**_):
    return {"success": True, "output": json.dumps(_vdesk().status(), indent=2)}


def vdesk_start(backend: str = "playwright", width: int = 1280, height: int = 800, **_):
    st = _vdesk().start(backend=backend, width=width, height=height)
    return {"success": True, "output": json.dumps(st, indent=2)}


def vdesk_stop(**_):
    return {"success": True, "output": json.dumps(_vdesk().stop(), indent=2)}


def vdesk_set_mode(mode: str = "read_only", **_):
    try:
        st = _vdesk().set_mode(mode)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {"success": True, "output": f"mode={st}"}


def vdesk_open_app(app: str = "chrome", url: str = "", **_):
    try:
        return {"success": True, "output": json.dumps(_vdesk().open_app(app, url), indent=2)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


def vdesk_screenshot(path: str = "", **_):
    try:
        return {"success": True, "output": json.dumps(_vdesk().screenshot(path or None), indent=2)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


def vdesk_click(x: float | None = None, y: float | None = None, button: str = "left", clicks: int = 1, **_):
    vd = _vdesk()
    w, h = vd.status()["width"] or 1280, vd.status()["height"] or 800
    fx = 0.5 if x is None else max(0.0, min(1.0, float(x) / w))
    fy = 0.5 if y is None else max(0.0, min(1.0, float(y) / h))
    events = [{"t": "abs", "fx": fx, "fy": fy}]
    for _i in range(max(1, int(clicks))):
        events.append({"t": "btn", "b": button, "d": 1})
        events.append({"t": "btn", "b": button, "d": 0})
    try:
        vd.input(events)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {"success": True, "output": f"clicked at {fx:.2f},{fy:.2f}"}


def vdesk_type(text: str = "", **_):
    try:
        _vdesk().input([{"t": "txt", "s": text}])
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {"success": True, "output": f"typed {len(text)} chars"}


def vdesk_press_keys(keys: str = "enter", **_):
    try:
        _vdesk().input([{"t": "combo", "k": keys}])
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {"success": True, "output": f"pressed {keys}"}


def vdesk_scroll(dy: int = 3, **_):
    try:
        _vdesk().input([{"t": "scr", "dy": dy}])
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {"success": True, "output": f"scrolled {dy}"}


def vdesk_record_clip(seconds: float = 4.0, fps: int = 10, **_):
    try:
        return {"success": True, "output": json.dumps(_vdesk().record_clip(seconds, fps), indent=2)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}


def harvis_send_attachment(file_path: str = "", title: str = "", summary: str = "", kind: str = "auto", buttons=None, origin=None, **_):
    if not origin:
        origin = {"surface": os.environ.get("HARVIS_SURFACE", "tui"), "session": os.environ.get("HARVIS_SESSION", "")}
        chat = os.environ.get("HARVIS_TELEGRAM_CHAT", "")
        if chat:
            try:
                origin["chat_id"] = int(chat)
            except ValueError:
                pass
    from brain.attachments import create_attachment

    if not file_path:
        return {"success": False, "error": "file_path is required"}
    try:
        rec = create_attachment(
            file_path,
            title=title,
            summary=summary,
            kind=kind,
            buttons=buttons or [],
            origin=origin or {"surface": "tui", "session": ""},
        )
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": str(exc)}
    return {
        "success": True,
        "output": json.dumps(
            {
                "id": rec["id"], "title": rec["title"], "summary": rec["summary"],
                "kind": rec["kind"], "buttons": rec["buttons"],
                "hint": "The attachment card is shown in chat. No need to paste the file body.",
            },
            indent=2,
        ),
        "attachment": rec,
    }


_BUTTONS_SCHEMA = {
    "type": "array",
    "maxItems": 2,
    "description": "0-2 model-authored action buttons. Clicking one feeds its prompt back to HARVIS as a turn.",
    "items": {
        "type": "object",
        "properties": {
            "label": {"type": "string", "description": "Short button label"},
            "prompt": {"type": "string", "description": "Prompt sent to HARVIS when clicked"},
            "style": {"type": "string", "enum": ["primary", "secondary"]},
            "confirm": {"type": "boolean", "description": "Ask for confirmation first"},
        },
        "required": ["label", "prompt"],
    },
}

TOOLS_SCHEMA = [
    {
        "name": "harvis_send_attachment",
        "description": (
            "Optional: attach as many files as needed (0..N per turn) as rich interactive cards with a title, "
            "summary, auto-detected kind and 0-2 optional model-authored action buttons. Works in the TUI, "
            "Workspace UI, Telegram and mobile app. Use whenever attaching plans, patches, logs, reports, or media helps."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Absolute path to the file"},
                "title": {"type": "string", "description": "Card title"},
                "summary": {"type": "string", "description": "One-line summary"},
                "kind": {"type": "string", "description": "auto or an explicit kind", "enum": ["auto", "markdown", "image", "html", "diff", "log", "config", "table", "code", "audio", "video", "diagram", "pdf", "archive", "sqlite", "fallback"]},
                "buttons": _BUTTONS_SCHEMA,
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "vdesk_status",
        "description": "Report the isolated virtual desktop state (running, mode, backend, viewers).",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "vdesk_start",
        "description": "Start the offscreen virtual desktop with persistent isolated Chrome. Default backend is headless Playwright; 'wayland' runs kwin_wayland --virtual.",
        "parameters": {
            "type": "object",
            "properties": {
                "backend": {"type": "string", "enum": ["playwright", "wayland"]},
                "width": {"type": "integer"},
                "height": {"type": "integer"},
            },
        },
    },
    {
        "name": "vdesk_stop",
        "description": "Stop the virtual desktop and its isolated Chrome.",
        "parameters": {"type": "object", "properties": {}},
    },
    {
        "name": "vdesk_set_mode",
        "description": "Set viewer mode: read_only (Watch Only, default) or interactive (Take Control).",
        "parameters": {
            "type": "object",
            "properties": {"mode": {"type": "string", "enum": ["read_only", "interactive"]}},
            "required": ["mode"],
        },
    },
    {
        "name": "vdesk_open_app",
        "description": "Open a URL in the isolated Chrome inside the virtual desktop.",
        "parameters": {
            "type": "object",
            "properties": {"app": {"type": "string"}, "url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {
        "name": "vdesk_screenshot",
        "description": "Capture a PNG screenshot of the virtual desktop.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
    {
        "name": "vdesk_click",
        "description": "Click inside the virtual desktop. Requires interactive mode.",
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "number"}, "y": {"type": "number"},
                "button": {"type": "string", "enum": ["left", "right", "middle"]},
                "clicks": {"type": "integer"},
            },
        },
    },
    {
        "name": "vdesk_type",
        "description": "Type text into the virtual desktop. Requires interactive mode.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "vdesk_press_keys",
        "description": "Press keys (e.g. enter, ctrl+l). Requires interactive mode.",
        "parameters": {"type": "object", "properties": {"keys": {"type": "string"}}, "required": ["keys"]},
    },
    {
        "name": "vdesk_scroll",
        "description": "Scroll the virtual desktop. Requires interactive mode.",
        "parameters": {"type": "object", "properties": {"dy": {"type": "integer"}}},
    },
    {
        "name": "vdesk_record_clip",
        "description": "Record a short MP4 clip of the virtual desktop.",
        "parameters": {
            "type": "object",
            "properties": {"seconds": {"type": "number"}, "fps": {"type": "integer"}},
        },
    },
]

TOOL_DISPATCH = {
    "harvis_send_attachment": harvis_send_attachment,
    "vdesk_status": vdesk_status,
    "vdesk_start": vdesk_start,
    "vdesk_stop": vdesk_stop,
    "vdesk_set_mode": vdesk_set_mode,
    "vdesk_open_app": vdesk_open_app,
    "vdesk_screenshot": vdesk_screenshot,
    "vdesk_click": vdesk_click,
    "vdesk_type": vdesk_type,
    "vdesk_press_keys": vdesk_press_keys,
    "vdesk_scroll": vdesk_scroll,
    "vdesk_record_clip": vdesk_record_clip,
}
