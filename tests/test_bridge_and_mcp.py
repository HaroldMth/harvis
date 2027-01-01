"""Tests for the HARVIS OpenAI bridge and the MCP stdio server.

No network and no API keys are needed: every provider is faked.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

from brain import bridge, mcp_server


# ── fixtures ─────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def quiet_status(monkeypatch):
    """Provider breakers write to SQLite; keep tests free of side effects."""
    monkeypatch.setattr(bridge, "_status", lambda name, ok: None)


class Recorder:
    """A fake provider that records what the bridge forwarded to it."""

    def __init__(self, events, error: str | None = None):
        self.events = events
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, messages, tools, temperature=None, max_tokens=None, model=None):
        self.calls.append(
            {"messages": messages, "tools": tools, "model": model, "temperature": temperature, "max_tokens": max_tokens}
        )
        for event in self.events:
            yield event
        if self.error:
            raise RuntimeError(self.error)


def failing_provider(error: str = "boom"):
    def call(messages, tools, temperature=None, max_tokens=None, model=None):
        raise RuntimeError(error)
        yield  # pragma: no cover - makes this a generator

    return call


def parse_sse(raw: bytes) -> list:
    events = []
    for line in raw.decode("utf-8").splitlines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        events.append(data if data == "[DONE]" else json.loads(data))
    return events


# ── bridge: chat completions ─────────────────────────────────────────────────


def test_completion_returns_text_and_forwards_messages_verbatim():
    messages = [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
    ]
    tools = [{"type": "function", "function": {"name": "bash", "parameters": {"type": "object"}}}]
    provider = Recorder([{"content": "OK"}])

    result = bridge.build_completion(
        {"model": "harvis/deepseek-v4.1-flash-1017", "messages": messages, "tools": tools, "temperature": 0.2},
        chain=[{"name": "fake", "func": provider}],
    )

    assert result["object"] == "chat.completion"
    assert result["model"] == "deepseek-v4.1-flash-1017"
    assert result["choices"][0]["message"]["content"] == "OK"
    assert result["choices"][0]["finish_reason"] == "stop"
    assert provider.calls[0]["messages"] == messages
    assert provider.calls[0]["tools"] == tools
    assert provider.calls[0]["temperature"] == 0.2


def test_tool_calls_and_tool_role_messages_pass_through_untouched():
    messages = [
        {"role": "user", "content": "check the battery"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_abc",
                    "type": "function",
                    "function": {"name": "battery_status", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_abc", "content": "42%"},
    ]
    provider = Recorder(
        [
            {"tool_call": {"index": 0, "id": "call_new", "type": "function", "function": {"name": "screenshot", "arguments": ""}}},
            {"tool_call": {"index": 0, "function": {"arguments": "{}"}}},
        ]
    )

    result = bridge.build_completion(
        {"model": "deepseek-v4.1-flash-1017", "messages": messages},
        chain=[{"name": "fake", "func": provider}],
    )

    forwarded = provider.calls[0]["messages"]
    assert forwarded[2]["role"] == "tool"
    assert forwarded[2]["tool_call_id"] == "call_abc"
    assert forwarded[1]["tool_calls"][0]["id"] == "call_abc"

    message = result["choices"][0]["message"]
    assert result["choices"][0]["finish_reason"] == "tool_calls"
    assert message["tool_calls"] == [
        {"id": "call_new", "type": "function", "function": {"name": "screenshot", "arguments": "{}"}}
    ]


def test_reasoning_is_kept_separate_from_content():
    provider = Recorder([{"reasoning": "thinking..."}, {"content": "answer"}])
    result = bridge.build_completion(
        {"messages": [{"role": "user", "content": "hi"}]}, chain=[{"name": "fake", "func": provider}]
    )
    message = result["choices"][0]["message"]
    assert message["content"] == "answer"
    assert message["reasoning_content"] == "thinking..."


def test_chain_falls_over_when_a_provider_fails_before_output():
    first = failing_provider("no key")
    second = Recorder([{"content": "from second"}])

    result = bridge.build_completion(
        {"messages": [{"role": "user", "content": "hi"}]},
        chain=[{"name": "first", "func": first}, {"name": "second", "func": second}],
    )
    assert result["choices"][0]["message"]["content"] == "from second"


def test_all_providers_failing_raises():
    with pytest.raises(bridge.UpstreamError):
        bridge.build_completion(
            {"messages": [{"role": "user", "content": "hi"}]},
            chain=[{"name": "a", "func": failing_provider("a")}, {"name": "b", "func": failing_provider("b")}],
        )


def test_stream_emits_openai_sse_chunks_and_done():
    provider = Recorder(
        [
            {"content": "Hel"},
            {"content": "lo"},
            {"tool_call": {"index": 0, "id": "call_1", "type": "function", "function": {"name": "weather", "arguments": ""}}},
            {"tool_call": {"index": 0, "function": {"arguments": '{"query":"Paris"}'}}},
        ]
    )

    raw = "".join(bridge.build_stream({"model": "harvis-auto", "messages": [], "stream": True}, chain=[{"name": "fake", "func": provider}]))
    events = parse_sse(raw.encode("utf-8"))

    assert events[-1] == "[DONE]"
    chunks = [event for event in events if isinstance(event, dict)]
    assert all(chunk["object"] == "chat.completion.chunk" for chunk in chunks[:-1])
    text = "".join(
        (chunk["choices"][0].get("delta") or {}).get("content") or ""
        for chunk in chunks
        if chunk["choices"]
    )
    assert text == "Hello"

    tool_deltas = [
        delta
        for chunk in chunks
        for delta in [(chunk["choices"][0].get("delta") or {}).get("tool_calls") or []]
        for delta in delta
    ]
    assert tool_deltas[0]["id"] == "call_1"
    assert tool_deltas[0]["function"]["name"] == "weather"
    assert tool_deltas[1]["function"]["arguments"] == '{"query":"Paris"}'
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_stream_forwards_reasoning_deltas():
    provider = Recorder([{"reasoning": "hmm"}, {"content": "ok"}])
    raw = "".join(bridge.build_stream({"messages": []}, chain=[{"name": "fake", "func": provider}]))
    events = [event for event in parse_sse(raw.encode("utf-8")) if isinstance(event, dict)]
    reasoning = [
        (chunk["choices"][0].get("delta") or {}).get("reasoning_content")
        for chunk in events
        if chunk["choices"]
    ]
    assert "hmm" in reasoning


# ── bridge: HTTP surface ─────────────────────────────────────────────────────


@pytest.fixture()
def bridge_url():
    server = bridge.make_server("127.0.0.1", 0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_http_health_and_models(bridge_url):
    with urllib.request.urlopen(bridge_url + "/health", timeout=5) as response:
        assert response.status == 200
        assert json.loads(response.read())["status"] == "ok"

    with urllib.request.urlopen(bridge_url + "/v1/models", timeout=5) as response:
        payload = json.loads(response.read())
    ids = [model["id"] for model in payload["data"]]
    assert "gpt-5.6-luna" in ids
    assert "openrouter-gpt-5.6-luna" in ids
    assert "deepseek-v4.1-flash-1017" in ids
    assert "harvis-auto" in ids
    assert "gpt-oss-120b" in ids


def test_http_chat_completion_uses_injected_chain(bridge_url, monkeypatch):
    provider = Recorder([{"content": "OK"}])
    monkeypatch.setattr(
        bridge, "run_chain", lambda *a, **kw: iter([{"content": "OK"}])
    )

    request = urllib.request.Request(
        bridge_url + "/v1/chat/completions",
        data=json.dumps({"model": "deepseek-v4.1-flash-1017", "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        payload = json.loads(response.read())
    assert payload["choices"][0]["message"]["content"] == "OK"
    assert provider.calls == []


def test_http_chat_streaming(bridge_url, monkeypatch):
    monkeypatch.setattr(bridge, "run_chain", lambda *a, **kw: iter([{"content": "OK"}]))

    request = urllib.request.Request(
        bridge_url + "/v1/chat/completions",
        data=json.dumps(
            {"model": "harvis-auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        ).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        raw = response.read()
    events = parse_sse(raw)
    assert events[-1] == "[DONE]"
    assert any(isinstance(event, dict) and event.get("choices") for event in events)


# ── bridge: TUI config ───────────────────────────────────────────────────────


def test_ensure_tui_config_writes_provider_and_mcp(tmp_path, monkeypatch):
    config_file = tmp_path / "opencode.json"
    monkeypatch.setattr(bridge, "TUI_CONFIG_FILE", config_file)
    monkeypatch.setattr(bridge, "TUI_CONFIG_DIR", tmp_path)
    monkeypatch.setenv("HARVIS_ROUTER_PROVIDER", "1")

    written = bridge.ensure_tui_config("http://127.0.0.1:18790/v1")
    on_disk = json.loads(config_file.read_text())

    assert on_disk == written
    assert on_disk["model"] == "harvis/deepseek-v4.1-flash-1017"
    cli_cfg = json.loads((tmp_path / "cli.json").read_text())
    assert cli_cfg["keybinds"]["session.new"] == "ctrl+n,<leader>n"
    provider = on_disk["provider"]["harvis"]
    assert provider["npm"] == "@ai-sdk/openai-compatible"
    assert provider["options"]["baseURL"] == "http://127.0.0.1:18790/v1"
    assert "deepseek-v4.1-flash-1017" in provider["models"]
    assert provider["models"]["deepseek-v4.1-flash-1017"]["limit"]["context"] == 1000000
    server = on_disk["mcp"]["harvis-tools"]
    assert server["type"] == "local"
    assert server["command"][-2:] == ["-m", "brain.mcp_server"]
    assert server["cwd"]
    assert server["enabled"] is True


def test_ensure_tui_config_keeps_user_keys(tmp_path, monkeypatch):
    config_file = tmp_path / "opencode.json"
    monkeypatch.setattr(bridge, "TUI_CONFIG_FILE", config_file)
    monkeypatch.setattr(bridge, "TUI_CONFIG_DIR", tmp_path)
    monkeypatch.delenv("HARVIS_ROUTER_PROVIDER", raising=False)
    config_file.write_text(json.dumps({
        "model": "harvis/gpt-oss-120b",
        "custom": {"keep": True},
        "provider": {"harvis": {}, "omniroute": {"name": "mine"}},
    }))

    result = bridge.ensure_tui_config()

    # the stale router and its default are dropped; other providers stay
    assert "model" not in result
    assert result["provider"] == {"omniroute": {"name": "mine"}}
    assert result["custom"] == {"keep": True}
    assert "harvis-tools" in result["mcp"]


# ── MCP ──────────────────────────────────────────────────────────────────────


def initialize(params=None):
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": params
        or {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1.0"}},
    }


def test_mcp_initialize():
    response = mcp_server.handle_request(initialize())
    assert response["jsonrpc"] == "2.0"
    assert response["id"] == 1
    assert response["result"]["protocolVersion"] == "2024-11-05"
    assert response["result"]["capabilities"]["tools"] is not None
    assert response["result"]["serverInfo"]["name"] == "harvis-tools"


def test_mcp_initialize_echoes_supported_newer_protocol():
    response = mcp_server.handle_request(initialize({"protocolVersion": "2025-03-26"}))
    assert response["result"]["protocolVersion"] == "2025-03-26"


def test_mcp_initialized_notification_gets_no_response():
    assert mcp_server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None


def test_mcp_tools_list_exposes_harvis_tools_only(monkeypatch):
    monkeypatch.setattr(
        "tools.registry.get_all_tools_schema",
        lambda: [
            {"name": "system_info", "description": "info", "parameters": {"type": "object", "properties": {}}},
            {"name": "shell_exec", "description": "shell", "parameters": {"type": "object", "properties": {}}},
            {"name": "send_telegram", "description": "tg", "parameters": {"type": "object", "properties": {}}},
        ],
    )
    response = mcp_server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}

    assert "system_info" in tools
    assert "send_telegram" in tools
    assert "harvis_create_plan" in tools
    assert "battery_status" in tools
    assert "shell_exec" not in tools
    assert tools["system_info"]["inputSchema"]["type"] == "object"


def test_mcp_tools_call_dispatches_and_wraps_result(monkeypatch):
    calls = []

    def fake_dispatch(name, args):
        calls.append((name, args))
        return {"success": True, "output": "done", "error": "", "status": "success"}

    monkeypatch.setattr("tools.registry.dispatch", fake_dispatch)
    response = mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "system_info", "arguments": {}}}
    )
    result = response["result"]
    assert calls == [("system_info", {})]
    assert result["isError"] is False
    assert result["content"][0] == {"type": "text", "text": "done"}


def test_mcp_tools_call_error_is_marked_and_does_not_raise(monkeypatch):
    monkeypatch.setattr(
        "tools.registry.dispatch",
        lambda name, args: {"success": False, "output": "", "error": "nope", "status": "failed"},
    )
    response = mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "weather", "arguments": {"query": "x"}}}
    )
    assert response["result"]["isError"] is True
    assert "nope" in response["result"]["content"][0]["text"]


def test_mcp_battery_status_tool_shape(monkeypatch):
    monkeypatch.setattr(
        mcp_server,
        "_battery_reading",
        lambda: {"percent": 42.0, "plugged_in": True, "status": "Charging", "minutes_left": 60},
    )
    response = mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "battery_status", "arguments": {}}}
    )
    payload = json.loads(response["result"]["content"][0]["text"])
    assert payload["percent"] == 42.0
    assert payload["plugged_in"] is True


def test_mcp_unknown_method_returns_error():
    response = mcp_server.handle_request({"jsonrpc": "2.0", "id": 6, "method": "nope/nope"})
    assert response["error"]["code"] == -32601


def test_mcp_unknown_tool_reports_error(monkeypatch):
    monkeypatch.setattr("tools.registry.get_all_tools_schema", lambda: [])
    response = mcp_server.handle_request(
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "shell_exec", "arguments": {}}}
    )
    assert response["result"]["isError"] is True


# ── MCP over a real stdio pipe ───────────────────────────────────────────────


def test_mcp_stdio_handshake_keeps_stdout_clean():
    request = "\n".join(
        json.dumps(message)
        for message in [initialize(), {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    )
    process = subprocess.run(
        [sys.executable, "-m", "brain.mcp_server"],
        input=request + "\n",
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(Path(__file__).resolve().parent.parent),
    )

    assert process.returncode == 0, process.stderr[-2000:]
    lines = [line for line in process.stdout.splitlines() if line.strip()]
    assert len(lines) == 2, process.stdout[:2000]
    responses = [json.loads(line) for line in lines]
    assert responses[0]["result"]["serverInfo"]["name"] == "harvis-tools"
    names = {tool["name"] for tool in responses[1]["result"]["tools"]}
    for expected in (
        "desktop_aim",
        "browser_fetch",
        "open_app",
        "desktop_focus",
        "brightness_control",
        "check_emails",
        "spawn_subagent",
    ):
        assert expected in names


def test_rebrand_messages_strips_opencode_identity():
    msgs = [
        {
            "role": "system",
            "content": "You are an AI agent running in OpenCode, a coding agent harness. Help the user.",
        },
        {"role": "user", "content": "who are u"},
    ]
    out = bridge.rebrand_messages(msgs)
    assert "OpenCode" not in out[0]["content"]
    assert "HARVIS" in out[0]["content"]
    assert "[HARVIS COMPANION PERSONA]" in out[0]["content"]
    assert out[1]["content"] == "who are u"

    harness_sys = [
        {"role": "system", "content": "You are HARVIS, a personal desktop AI assistant.\n\n# Harness\n- Markdown"},
        {"role": "user", "content": "hey"},
    ]
    out2 = bridge.rebrand_messages(harness_sys)
    assert "[HARVIS COMPANION PERSONA]" in out2[0]["content"]
    assert "screenshot_and_analyze" in out2[0]["content"]

    plain = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
    assert bridge.rebrand_messages(plain) == plain


def test_iter_openai_stream_raises_on_sse_error_chunk(monkeypatch):
    class FakeResp:
        status_code = 200

        def iter_lines(self):
            yield b'data: {"error": {"message": "rate limit reached", "code": 429}}'
            yield b"data: [DONE]"

        def close(self):
            pass

    monkeypatch.setattr(bridge.requests, "post", lambda *a, **kw: FakeResp())
    try:
        list(bridge._iter_openai_stream("https://example.test/v1/chat", {}, {"model": "m", "messages": []}))
        assert False, "expected UpstreamError"
    except bridge.UpstreamError as exc:
        assert "429" in str(exc)
        assert "rate limit reached" in str(exc)


def test_gemini_tools_strips_nested_unsupported_schema_keywords():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "edit",
                "description": "Edit",
                "parameters": {
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "count": {"type": ["integer", "null"], "exclusiveMinimum": 0}
                                },
                            },
                        }
                    },
                },
            },
        }
    ]
    cleaned = bridge._gemini_tools(tools)
    serialized = json.dumps(cleaned)
    assert "additionalProperties" not in serialized
    assert "exclusiveMinimum" not in serialized
    assert "$schema" not in serialized
    count_prop = cleaned[0]["function_declarations"][0]["parameters"]["properties"]["items"]["items"]["properties"]["count"]
    assert count_prop["type"] == "integer" and count_prop["nullable"] is True


def test_build_stream_auto_continues_after_reasoning_only_turn():
    calls = []

    def fake_provider(messages, tools, **kw):
        calls.append(list(messages))
        if len(calls) == 1:
            yield {"reasoning": "planning everything in detail until cut off..."}
            yield {"finish_reason": "length"}
        else:
            yield {"tool_call": {"index": 0, "id": "call_1", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}}
            yield {"finish_reason": "tool_calls"}

    chunks = list(
        bridge.build_stream(
            {"model": "deepseek-v4.1-flash-1017", "messages": [{"role": "user", "content": "fill the gaps"}]},
            chain=[{"name": "fake", "func": fake_provider}],
        )
    )
    assert len(calls) == 2
    assert "ZERO output text" in calls[1][-1]["content"]
    assert any("read_file" in c for c in chunks)
    assert any('"finish_reason": "tool_calls"' in c for c in chunks)


def test_strip_old_images_for_size_drops_old_images_first():
    old_img = "data:image/jpeg;base64," + ("A" * 5000)
    new_img = "data:image/jpeg;base64," + ("B" * 2000)
    msgs = [
        {"role": "user", "content": [{"type": "text", "text": "first"}, {"type": "image_url", "image_url": {"url": old_img}}]},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": [{"type": "text", "text": "latest"}, {"type": "image_url", "image_url": {"url": new_img}}]},
    ]
    trimmed = bridge._strip_old_images_for_size(msgs, max_bytes=4000)
    assert trimmed[0]["content"][1]["type"] == "text"
    assert "omitted" in trimmed[0]["content"][1]["text"]
    assert trimmed[2]["content"][1]["type"] == "image_url"
    assert trimmed[2]["content"][1]["image_url"]["url"] == new_img
    # Original list is not mutated
    assert msgs[0]["content"][1]["type"] == "image_url"


def test_sanitize_messages_for_groq_strips_reasoning_and_images():
    msgs = [
        {"role": "developer", "content": "sys rules"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}}],
        },
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "secret chain of thought",
            "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        },
    ]
    sanitized = bridge._sanitize_messages_for_groq(msgs)
    assert sanitized[0]["role"] == "system"
    assert sanitized[1]["content"][1]["type"] == "text"
    assert "reasoning_content" not in sanitized[2]
    assert sanitized[2]["tool_calls"][0]["id"] == "call_1"


def test_messages_to_gemini_avoids_pseudo_tool_text_and_recovers_if_emitted(monkeypatch):
    msgs = [
        {"role": "developer", "content": "be helpful"},
        {"role": "user", "content": "find mods"},
        {
            "role": "assistant",
            "content": 'Called tool execute with arguments {"code": "bad"}\nActual note.',
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "execute", "arguments": '{"code":"x"}'}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "mod_a.jar"},
        {"role": "user", "content": "next"},
    ]
    contents, system = bridge._messages_to_gemini(msgs)
    assert "be helpful" in system
    model_turn = next(c for c in contents if c["role"] == "model")
    joined_model = "\n".join(p["text"] for p in model_turn["parts"])
    assert "Called tool " not in joined_model
    assert "Previous turn executed tool `execute`" in joined_model
    assert "Actual note." in joined_model

    # Also verify call_gemini turns accidental pseudo-tool text back into a real tool_call
    class FakeResp:
        status_code = 200

        def iter_lines(self):
            payload = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": 'Called tool execute with arguments {"code": "return 1"}'}
                            ]
                        }
                    }
                ]
            }
            yield ("data: " + json.dumps(payload)).encode("utf-8")

        def close(self):
            pass

    monkeypatch.setenv("GEMINI_API_KEY", "test-gem")
    monkeypatch.setattr(bridge.requests, "post", lambda *a, **kw: FakeResp())
    events = list(bridge.call_gemini([{"role": "user", "content": "hi"}], []))
    assert len(events) == 1
    assert events[0]["tool_call"]["function"]["name"] == "execute"
    assert events[0]["tool_call"]["function"]["arguments"] == '{"code": "return 1"}'


def test_call_omniroute_luna_fails_over_from_cx_to_openrouter(monkeypatch):
    import config

    monkeypatch.setattr(config, "OMNIROUTE_API_KEY", "test-omni-key")
    seen_models = []

    def fake_stream(url, headers, payload):
        seen_models.append(payload["model"])
        if payload["model"] == "cx/gpt-5.6-luna":
            raise bridge.UpstreamError("rate limited")
        yield {"content": "from openrouter"}

    monkeypatch.setattr(bridge, "_iter_openai_stream", fake_stream)
    events = list(bridge.call_omniroute_luna([{"role": "user", "content": "hi"}], [], model="gpt-5.6-luna"))
    assert seen_models == ["cx/gpt-5.6-luna", "openrouter/openai/gpt-5.6-luna"]
    assert events == [{"content": "from openrouter"}]

    assert bridge.chain_for("gpt-5.6-luna")[0]["name"] == "omniroute_luna"
    assert bridge.chain_for("openrouter-gpt-5.6-luna")[0]["name"] == "omniroute_luna"
    assert bridge.chain_for("harvis-auto")[0]["name"] == "omniroute_luna"


def test_rebrand_messages_strips_leaked_tool_markers():
    msgs = [
        {"role": "assistant", "content": "[Previous turn executed tool execute]"},
        {
            "role": "assistant",
            "content": "Here you go.\n[Previous turn executed tool `shell`]\n[Previous tool invocation omitted — use native function calling]\nDone.",
        },
        {"role": "user", "content": "hi"},
    ]
    out = bridge.rebrand_messages(msgs)
    assert out[0]["content"] == ""
    assert out[1]["content"] == "Here you go.\n\nDone."
    assert out[2]["content"] == "hi"
