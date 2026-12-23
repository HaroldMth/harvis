"""HARVIS MCP server (stdio, JSON-RPC 2.0).

Exposes HARVIS-only tools to the OpenCode TUI: desktop vision/control, the
planner, Telegram, session and system helpers. OpenCode already ships Bash,
Read, Edit, Write, Glob and Grep, so ``shell_exec`` and ``file_op`` are NOT
exposed here.

Run by opencode as:  python -m brain.mcp_server

stdout carries ONLY JSON-RPC frames. All logging and stray prints go to
stderr, because one stray line on stdout breaks the handshake.
"""

from __future__ import annotations

import io
import json
import logging
import sys
import traceback

# Anything that writes to stdout before we start serving must not reach the
# protocol channel: keep the real stdout and route the rest to stderr.
_REAL_STDOUT = sys.stdout
sys.stdout = sys.stderr

from brain.paths import HARVIS_LOGS  # noqa: E402

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26"}
SERVER_INFO = {"name": "harvis-tools", "version": "1.0.0"}

EXPOSED_TOOLS = (
    # Vision, Screen & Wayland Desktop Control
    "screenshot_and_analyze",
    "screenshot",
    "analyze_image",
    "desktop_look",
    "desktop_aim",
    "desktop_focus",
    "desktop_scroll",
    "desktop_screen_info",
    "desktop_locate_text",
    "desktop_find",
    "desktop_click_element",
    "desktop_click_text",
    "desktop_click_icon",
    "desktop_click",
    "desktop_press_keys",
    "desktop_type",
    # Apps, Browser & Media
    "open_app",
    "close_app",
    "open_url",
    "browser_fetch",
    "play_song",
    "clipboard",
    "media_control",
    "volume_control",
    "brightness_control",
    # System, Utilities & Comms
    "system_info",
    "battery_status",
    "weather",
    "notify",
    "timer",
    "send_telegram",
    "ask_telegram",
    "check_emails",
    "send_email",
    # HARVIS Planning, Memory & Subagents
    "session_manager",
    "harvis_create_plan",
    "self_improvement_log",
    "spawn_subagent",
    # HARVIS Mobile pairing
    "mobile_pairing",
    # Attachments + isolated virtual desktop
    "harvis_send_attachment",
    "vdesk_status",
    "vdesk_start",
    "vdesk_stop",
    "vdesk_set_mode",
    "vdesk_open_app",
    "vdesk_screenshot",
    "vdesk_click",
    "vdesk_type",
    "vdesk_press_keys",
    "vdesk_scroll",
    "vdesk_record_clip",
)

EXTRA_SCHEMAS = {
    "battery_status": {
        "name": "battery_status",
        "description": "Report the laptop battery charge level, charging state and time left.",
        "parameters": {"type": "object", "properties": {}},
    },
    "harvis_create_plan": {
        "name": "harvis_create_plan",
        "description": (
            "Write a full HARVIS technical plan (BUILD/IMPLEMENTATION/REFACTOR/FIX) to "
            ".harvis/plans/<slug>/ and return its path and summary. Use before large changes."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "The task or goal to plan"},
                "active_dir": {
                    "type": "string",
                    "description": "Project root where .harvis/plans should be written",
                },
            },
            "required": ["task"],
        },
    },
}


def _setup_logging() -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    try:
        HARVIS_LOGS.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(HARVIS_LOGS / "mcp.log", encoding="utf-8"))
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=handlers,
    )


logger = logging.getLogger("harvis.mcp")


# ── tool schemas ─────────────────────────────────────────────────────────────


def tool_schemas() -> list[dict]:
    from tools.registry import get_all_tools_schema

    by_name = {}
    for schema in get_all_tools_schema():
        name = schema.get("name")
        if name:
            by_name[name] = schema
    by_name.update(EXTRA_SCHEMAS)

    tools = []
    for name in EXPOSED_TOOLS:
        schema = by_name.get(name)
        if not schema:
            logger.warning("tool %s is not registered, skipping it in MCP", name)
            continue
        tools.append(
            {
                "name": name,
                "description": schema.get("description", ""),
                "inputSchema": schema.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return tools


# ── tools ────────────────────────────────────────────────────────────────────


def _battery_reading() -> dict | None:
    """Read the first battery from sysfs. No third-party dependency."""
    from pathlib import Path

    root = Path("/sys/class/power_supply")
    if not root.is_dir():
        return None
    for battery in sorted(root.glob("BAT*")):
        try:
            percent = float((battery / "capacity").read_text().strip())
        except Exception:
            continue
        status = "Unknown"
        try:
            status = (battery / "status").read_text().strip()
        except Exception:
            pass
        minutes = None
        try:
            energy_now = float((battery / "energy_now").read_text().strip())
            power_now = float((battery / "power_now").read_text().strip())
            if power_now > 0 and status.lower() == "discharging":
                minutes = int((energy_now / power_now) * 60)
        except Exception:
            pass
        return {
            "percent": round(percent, 1),
            "plugged_in": status.lower() in ("charging", "full"),
            "status": status,
            "minutes_left": minutes,
        }
    return None


def _battery_status(args: dict) -> dict:
    reading = _battery_reading()
    if not reading:
        return {"success": False, "error": "no battery found on this machine"}
    return {"success": True, "output": json.dumps(reading)}


def _create_plan(args: dict) -> dict:
    from brain.planner import generate_plan

    task = args.get("task") or args.get("prompt") or ""
    if not task:
        return {"success": False, "error": "harvis_create_plan needs a 'task' string"}
    plan = generate_plan(task, active_dir=args.get("active_dir"))
    if not plan:
        return {"success": False, "error": "plan generation failed (no plan returned)"}
    return {
        "success": True,
        "output": json.dumps(
            {
                "title": plan.get("title"),
                "plan_type": plan.get("plan_type"),
                "path": plan.get("plan_file"),
                "summary": plan.get("summary"),
                "checklist": plan.get("checklist"),
            },
            indent=2,
        ),
    }


def call_tool(name: str, args: dict) -> dict:
    """Run one HARVIS tool and normalize the result for MCP."""
    if not isinstance(args, dict):
        args = {}
    if name == "harvis_create_plan":
        return _create_plan(args)
    if name == "battery_status":
        return _battery_status(args)
    if name not in EXPOSED_TOOLS:
        return {"success": False, "error": f"tool '{name}' is not exposed by HARVIS"}

    from tools.registry import dispatch

    # Keep stdout clean even if a tool prints.
    buffer = io.StringIO()
    saved = sys.stdout
    sys.stdout = buffer
    try:
        result = dispatch(name, args)
    finally:
        sys.stdout = saved
    noise = buffer.getvalue()
    if noise:
        logger.info("stdout from tool %s: %s", name, noise[:2000])
    return result


# ── JSON-RPC ─────────────────────────────────────────────────────────────────


def _result(request_id, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def handle_request(message: dict) -> dict | None:
    """Handle one JSON-RPC message. Returns the response, or None for notifications."""
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if request_id is None and method and method.startswith("notifications/"):
        return None

    if method == "initialize":
        version = params.get("protocolVersion")
        return _result(
            request_id,
            {
                "protocolVersion": version if version in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
            },
        )

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if method == "ping":
        return _result(request_id, {})

    if method == "tools/list":
        return _result(request_id, {"tools": tool_schemas()})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not name:
            return _error(request_id, -32602, "tools/call needs a 'name'")
        try:
            result = call_tool(name, arguments)
        except Exception as exc:  # noqa: BLE001 - never hang the agent loop
            logger.error("tool %s crashed: %s", name, traceback.format_exc())
            return _result(
                request_id,
                {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
            )

        if not isinstance(result, dict):
            result = {"success": True, "output": str(result)}
        failed = not result.get("success", False)
        text = result.get("error") if failed else result.get("output")
        if failed:
            text = f"Error: {result.get('error') or 'tool failed'}"
        text = str(text if text is not None else "")
        att = result.get("attachment")
        if not failed and isinstance(att, dict):
            # Render a legible card block in the TUI timeline, then a compact
            # machine marker for clients that draw a real card.
            lines = [f"\u256d\u2500 \U0001F4CE {att.get('title', '')} \u2014 [{att.get('kind', '')}]"]
            if att.get("summary"):
                lines.append(f"\u2502 {att['summary']}")
            for i, b in enumerate(att.get("buttons") or [], start=1):
                lines.append(f"\u2502 [{i}] {b.get('label', '')}")
            lines.append(f"\u2570\u2500 {att.get('file_path', '')}")
            card = "\n".join(lines)
            text = f"{card}\nHARVIS_ATTACHMENT:{json.dumps(att, separators=(',', ':'))}"
        return _result(
            request_id,
            {
                "content": [{"type": "text", "text": text}],
                "isError": bool(failed),
            },
        )

    if method == "resources/list":
        return _result(request_id, {"resources": []})

    if method == "resources/templates/list":
        return _result(request_id, {"resourceTemplates": []})

    if method == "prompts/list":
        return _result(request_id, {"prompts": []})

    return _error(request_id, -32601, f"method not found: {method}")


def _write(payload: dict) -> None:
    _REAL_STDOUT.write(json.dumps(payload) + "\n")
    _REAL_STDOUT.flush()


def main() -> int:
    _setup_logging()
    logger.info("HARVIS MCP server ready on stdio")

    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except Exception:
            _write(_error(None, -32700, "parse error"))
            continue

        if isinstance(message, list):
            responses = [r for r in (handle_request(item) for item in message if isinstance(item, dict)) if r]
            if responses:
                _write(responses)
            continue

        if not isinstance(message, dict):
            _write(_error(None, -32600, "invalid request"))
            continue

        try:
            response = handle_request(message)
        except Exception as exc:  # noqa: BLE001
            logger.error("request failed: %s", traceback.format_exc())
            response = _error(message.get("id"), -32603, f"internal error: {exc}")
        if response is not None:
            _write(response)

    return 0


if __name__ == "__main__":
    sys.exit(main())
