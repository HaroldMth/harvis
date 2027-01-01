"""HARVIS OpenAI-compatible bridge.

The rebranded OpenCode TUI talks to one local endpoint:

    POST http://127.0.0.1:18790/v1/chat/completions   (JSON or SSE)
    GET  http://127.0.0.1:18790/v1/models
    GET  http://127.0.0.1:18790/health

OpenCode's own messages and tool schemas are forwarded to the HARVIS provider
chain (Directionally Local multi-account -> Groq 120B -> Groq Qwen -> Gemini)
without the flattening that ``brain.providers.map_history_to_openai`` applies,
so native ``tool_calls`` / ``tool_call_id`` / ``reasoning_content`` survive.

Run it with ``python main.py --serve`` (systemd ``byteai.service``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterable, Iterator

import requests

from brain.paths import HARVIS_DIR, REPO_ROOT, TUI_CONFIG_DIR, TUI_CONFIG_FILE
from brain.router import _status, _usable

logger = logging.getLogger("harvis.bridge")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18790

DL_URL = "https://free.directionallylocal.com/v1/chat/completions"
DL_MODEL = "deepseek/deepseek-v4.1-flash-1017"
OMNIROUTE_URL = os.environ.get("HARVIS_OMNIROUTE_URL", "http://127.0.0.1:20128/v1/chat/completions")
LUNA_MODEL = "gpt-5.6-luna"
LUNA_OR_MODEL = "openrouter-gpt-5.6-luna"
LUNA_CANDIDATES = ("cx/gpt-5.6-luna", "openrouter/openai/gpt-5.6-luna")
PARTICLE_MODEL = "particle-1"
PARTICLE_UPSTREAM = "openrouter/particle-ai/particle-1:free"
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_120B_MODEL = "openai/gpt-oss-120b"
GROQ_QWEN_MODEL = "qwen/qwen3.8-27b"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash"]

DEFAULT_MODEL = "deepseek-v4.1-flash-1017"
AUTO_MODEL = "harvis-auto"
# The TUI builds a "dev" channel binary, whose managed service defaults to port
# 0xc0de (49374) — the same port a stock OpenCode install uses. Keep HARVIS on
# its own port so both can run side by side.
TUI_SERVICE_PORT = 18791

MODEL_CATALOG = [
    {
        "id": LUNA_MODEL,
        "name": "GPT-5.6 Luna (OmniRoute CX -> OpenRouter)",
        "context": 872000,
        "output": 128000,
    },
    {
        "id": LUNA_OR_MODEL,
        "name": "GPT-5.6 Luna (OpenRouter Direct)",
        "context": 1050000,
        "output": 128000,
    },
    {
        "id": PARTICLE_MODEL,
        "name": "Particle-1 Free (OmniRoute -> OpenRouter)",
        "context": 1048576,
        "output": 128000,
    },
    {
        "id": DEFAULT_MODEL,
        "name": "DeepSeek V4.1 Flash (HARVIS DL Pool)",
        "context": 1000000,
        "output": 65536,
    },
    {
        "id": AUTO_MODEL,
        "name": "HARVIS Auto Router (Luna -> DL -> Groq -> Gemini)",
        "context": 128000,
        "output": 8192,
    },
    {
        "id": "gpt-oss-120b",
        "name": "GPT-OSS 120B (Groq)",
        "context": 128000,
        "output": 8192,
    },
    {
        "id": "deepseek/deepseek-v4.1-flash:free",
        "name": "DeepSeek V4.1 Flash Free (Token Harbor)",
        "context": 1048576,
        "output": 131072,
    },
]


class UpstreamError(RuntimeError):
    """A provider failed before or during a request."""


# ── helpers ───────────────────────────────────────────────────────────────────


def requested_model(body: dict) -> str:
    model = str(body.get("model") or DEFAULT_MODEL)
    if "/" in model:
        model = model.split("/", 1)[1]
    return model or DEFAULT_MODEL


def _clean_dl_banner(text: str) -> str:
    if text.startswith("[dl.new]"):
        return re.sub(r"^\[dl\.new\][^\n]*\n*", "", text)
    return text


_OC_INTRO = re.compile(
    r"You are (?:an AI agent running in OpenCode, a coding agent harness|opencode, an interactive CLI tool that helps users with software engineering tasks)\.",
    re.IGNORECASE,
)
_OC_WORD = re.compile(r"\bOpenCode\b", re.IGNORECASE)
_HARNESS_MARKER = re.compile(r"(?:You are HARVIS,|# Harness\b|# Working in codebases\b)")
_LEAKED_TOOL_MARKER_RE = re.compile(
    r"(?:^\s*(?:\[Previous (?:turn executed tool `?[a-zA-Z0-9_-]+`?|tool invocation omitted[^\]]*)\]|\[Previous tool result\]:.*)\s*$|\s*\[thought\]\s*)",
    re.MULTILINE,
)


def _strip_leaked_tool_markers(text: str) -> str:
    if "[Previous " not in text and "[thought]" not in text:
        return text
    cleaned = _LEAKED_TOOL_MARKER_RE.sub(" ", text)
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned


def rebrand_messages(messages: list) -> list:
    """Replace residual OpenCode identity text and attach HARVIS's TUI persona to harness prompts."""
    from brain.prompts import TUI_PERSONA
    from config import USER_NAME

    owner = USER_NAME if USER_NAME and USER_NAME != "User" else "the user"
    identity_line = f"You are HARVIS, {owner}'s personal desktop AI assistant and coding engineer."

    def _rewrite_system(text: str) -> tuple[str, bool]:
        changed = False
        if _OC_WORD.search(text):
            text = _OC_INTRO.sub(identity_line, text)
            text = _OC_WORD.sub("HARVIS", text)
            changed = True
        if (_HARNESS_MARKER.search(text) or changed) and "[HARVIS COMPANION PERSONA]" not in text:
            text = f"{text.rstrip()}\n\n{TUI_PERSONA}"
            changed = True
        return text, changed

    out = []
    for msg in messages:
        if not isinstance(msg, dict):
            out.append(msg)
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            if isinstance(content, str):
                cleaned = _strip_leaked_tool_markers(content)
                if cleaned != content:
                    out.append({**msg, "content": cleaned})
                    continue
            out.append(msg)
            continue
        if role not in ("system", "developer"):
            out.append(msg)
            continue
        if isinstance(content, str):
            new_text, changed = _rewrite_system(content)
            out.append({**msg, "content": new_text} if changed else msg)
        elif isinstance(content, list):
            changed = False
            new_parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    new_text, part_changed = _rewrite_system(part["text"])
                    if part_changed:
                        new_parts.append({**part, "text": new_text})
                        changed = True
                        continue
                new_parts.append(part)
            out.append({**msg, "content": new_parts} if changed else msg)
        else:
            out.append(msg)
    return out


def _timeout() -> tuple:
    return (15, 300)


def _payload(model: str, messages: list, tools: list, temperature, max_tokens) -> dict:
    payload: dict = {"model": model, "messages": messages}
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    if temperature is not None:
        payload["temperature"] = temperature
    if max_tokens is not None:
        payload["max_tokens"] = max_tokens
    return payload


def _iter_openai_stream(url: str, headers: dict, payload: dict) -> Iterator[dict]:
    """POST an OpenAI-compatible chat request and yield the deltas we care about.

    Yields ``{"content"|"reasoning": str}``, ``{"tool_call": {...}}`` and
    ``{"usage": {...}}`` events.
    """
    body = dict(payload)
    body["stream"] = True
    resp = requests.post(url, headers=headers, json=body, stream=True, timeout=_timeout())
    if resp.status_code != 200:
        detail = resp.text[:800]
        resp.close()
        raise UpstreamError(f"{url} returned {resp.status_code}: {detail}")

    try:
        for line in resp.iter_lines():
            if not line:
                continue
            line_str = line.decode("utf-8", errors="replace").strip()
            if not line_str.startswith("data:"):
                continue
            data_str = line_str[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                data = json.loads(data_str)
            except Exception:
                continue

            err = data.get("error")
            if err:
                detail = json.dumps(err) if isinstance(err, dict) else str(err)
                raise UpstreamError(f"{url} stream error: {detail[:800]}")

            if isinstance(data.get("usage"), dict):
                yield {"usage": data["usage"]}

            for choice in data.get("choices") or []:
                delta = choice.get("delta") or {}
                reasoning = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thought")
                if reasoning:
                    yield {"reasoning": reasoning}
                content = delta.get("content")
                if isinstance(content, str) and content:
                    yield {"content": content}
                for call in delta.get("tool_calls") or []:
                    if isinstance(call, dict):
                        yield {"tool_call": call}
                fr = choice.get("finish_reason")
                if fr:
                    yield {"finish_reason": fr}
    finally:
        resp.close()


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "".join(parts)
    return "" if content is None else str(content)


# ── providers ─────────────────────────────────────────────────────────────────


DL_MAX_PAYLOAD_BYTES = 6_500_000


def _strip_old_images_for_size(messages: list, max_bytes: int = DL_MAX_PAYLOAD_BYTES) -> list:
    """Keep recent turns intact while dropping older base64 images/outputs if payload exceeds max_bytes."""
    try:
        if len(json.dumps(messages).encode("utf-8")) <= max_bytes:
            return messages
    except Exception:
        return messages

    trimmed = [dict(m) if isinstance(m, dict) else m for m in messages]
    user_indices = [i for i, m in enumerate(trimmed) if isinstance(m, dict) and m.get("role") == "user"]
    last_user_idx = user_indices[-1] if user_indices else -1

    # Pass 1: drop image_url blobs from earlier user turns (keep latest user turn images if possible).
    for idx in user_indices:
        if idx == last_user_idx:
            continue
        content = trimmed[idx].get("content")
        if not isinstance(content, list):
            continue
        new_parts = []
        changed = False
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                new_parts.append({"type": "text", "text": "[Earlier image omitted to fit 8 MB limit]"})
                changed = True
            else:
                new_parts.append(part)
        if changed:
            trimmed[idx]["content"] = new_parts

    if len(json.dumps(trimmed).encode("utf-8")) <= max_bytes:
        return trimmed

    # Pass 2: if latest user turn itself carries many images or giant tool outputs remain, trim oldest tool outputs & images.
    for idx, msg in enumerate(trimmed):
        if not isinstance(msg, dict):
            continue
        if msg.get("role") == "tool" and isinstance(msg.get("content"), str) and len(msg["content"]) > 8000:
            msg["content"] = msg["content"][:8000] + "\n...[truncated to fit request limit]"
        elif isinstance(msg.get("content"), list):
            new_parts = []
            changed = False
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    new_parts.append({"type": "text", "text": "[Image omitted to fit 8 MB limit]"})
                    changed = True
                else:
                    new_parts.append(part)
            if changed:
                msg["content"] = new_parts
        if len(json.dumps(trimmed).encode("utf-8")) <= max_bytes:
            break

    return trimmed


def call_dl_deepseek(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import get_dl_accounts

    accounts = get_dl_accounts()
    if not accounts:
        raise UpstreamError("Directionally Local API key is not configured")

    dl_messages = _strip_old_images_for_size(messages)
    payload = _payload(DL_MODEL, dl_messages, tools, temperature, max_tokens)

    for account in accounts:
        key = account.get("apiKey")
        login = account.get("login", "unknown")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
        first = True
        emitted = False
        try:
            for event in _iter_openai_stream(DL_URL, headers, payload):
                if first and "content" in event:
                    event["content"] = _clean_dl_banner(event["content"])
                    first = False
                emitted = True
                yield event
            return
        except Exception as exc:  # noqa: BLE001 - fail over to the next account
            if emitted:
                raise
            message = str(exc)
            if "401" in message and account.get("refresh_token"):
                refreshed = {a.get("login"): a for a in get_dl_accounts(force_refresh=True)}
                fresh = refreshed.get(login)
                if fresh and fresh.get("apiKey") != key:
                    headers["Authorization"] = f"Bearer {fresh['apiKey']}"
                    try:
                        for event in _iter_openai_stream(DL_URL, headers, payload):
                            yield event
                        return
                    except Exception as retry_exc:  # noqa: BLE001
                        message = str(retry_exc)
            logger.warning("DL account %s failed: %s", login, message)
            if "402" in message or "basic_limit" in message or "429" in message or "401" in message:
                continue
            if "quota" in message.lower():
                continue
            raise UpstreamError(f"Directionally Local: {message}") from exc

    raise UpstreamError("All Directionally Local accounts are exhausted")


_GROQ_DROP_KEYS = ("reasoning_content", "reasoning", "thought")


def _sanitize_messages_for_groq(messages: list) -> list:
    """Strip fields and non-text media parts rejected by Groq's chat completions API."""
    cleaned: list = []
    for raw in messages:
        if not isinstance(raw, dict):
            cleaned.append(raw)
            continue
        msg = {k: v for k, v in raw.items() if k not in _GROQ_DROP_KEYS}
        if msg.get("role") == "developer":
            msg["role"] = "system"
        content = msg.get("content")
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "image_url":
                    parts.append({"type": "text", "text": "[Image omitted for text fallback model]"})
                else:
                    parts.append(item)
            msg["content"] = parts
        if msg.get("role") == "assistant" and msg.get("content") is None and not msg.get("tool_calls"):
            msg["content"] = ""
        cleaned.append(msg)
    return cleaned


def _call_groq(groq_model: str, max_output_tokens: int):
    def call(messages, tools, temperature=None, max_tokens=None, model=None):
        from config import GROQ_API_KEY

        if not GROQ_API_KEY:
            raise UpstreamError("Groq API key is not configured")
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {GROQ_API_KEY}"}
        groq_messages = _sanitize_messages_for_groq(messages)
        capped = min(max_tokens, max_output_tokens) if max_tokens else None
        payload = _payload(groq_model, groq_messages, tools, temperature, capped)
        yield from _iter_openai_stream(GROQ_URL, headers, payload)

    return call


call_groq_120b = _call_groq(GROQ_120B_MODEL, 65536)
call_groq_qwen = _call_groq(GROQ_QWEN_MODEL, 16384)


_FAKE_TOOL_TEXT_RE = re.compile(
    r"^\s*Called tool ([a-zA-Z0-9_-]+) with arguments (\{.*\})\s*$",
    re.DOTALL,
)
_POISONED_TOOL_LINE_RE = re.compile(
    r"Called tool [a-zA-Z0-9_-]+ with arguments \{.*",
)


def _append_gemini_turn(contents: list, role: str, parts: list) -> None:
    if not parts:
        return
    if contents and contents[-1].get("role") == role:
        contents[-1]["parts"].extend(parts)
    else:
        contents.append({"role": role, "parts": list(parts)})


def _messages_to_gemini(messages: list) -> tuple[list, str]:
    """Flatten an OpenAI history to Gemini contents.

    Gemini rejects historical ``functionCall`` parts without their original
    ``thoughtSignature``, so prior tool turns are summarized cleanly without
    emitting raw pseudo-call templates that tempt Gemini to output text instead
    of calling native functions.
    """
    contents: list = []
    system_parts: list[str] = []

    for message in messages:
        role = message.get("role")
        content = message.get("content")

        if role in ("system", "developer"):
            text = _text_of(content)
            if text:
                system_parts.append(text)
            continue

        if role == "user":
            parts = []
            if isinstance(content, list):
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    if item.get("type") == "text":
                        parts.append({"text": str(item.get("text", ""))})
                    elif item.get("type") == "image_url":
                        url = (item.get("image_url") or {}).get("url", "")
                        if "base64," in url:
                            header, data = url.split("base64,", 1)
                            mime = header.split(";")[0].replace("data:", "") or "image/jpeg"
                            parts.append({"inline_data": {"mime_type": mime, "data": data}})
            else:
                text = _text_of(content)
                if text:
                    parts.append({"text": text})
            _append_gemini_turn(contents, "user", parts)
            continue

        if role == "assistant":
            text = _text_of(content)
            lines = []
            if text:
                cleaned = _POISONED_TOOL_LINE_RE.sub(
                    "[Previous tool invocation omitted — use native function calling]", text
                ).strip()
                if cleaned:
                    lines.append(cleaned)
            for call in message.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                if fn.get("name"):
                    lines.append(f"[Previous turn executed tool `{fn['name']}`]")
            parts = [{"text": "\n".join(lines)}] if lines else []
            _append_gemini_turn(contents, "model", parts)
            continue

        if role == "tool":
            text = _text_of(content)
            _append_gemini_turn(contents, "user", [{"text": f"[Previous tool result]: {text[:4000]}"}])
            continue

    return contents, "\n\n".join(system_parts)


_GEMINI_TOOL_STRIP = {
    "$schema",
    "$id",
    "$ref",
    "$defs",
    "$comment",
    "definitions",
    "additionalProperties",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "const",
    "propertyNames",
    "default",
    "examples",
    "title",
    "patternProperties",
    "minProperties",
    "maxProperties",
    "dependentRequired",
}


def _clean_gemini_schema(node):
    """Recursively strip JSON Schema keywords rejected by Gemini's FunctionDeclaration API."""
    if isinstance(node, list):
        return [_clean_gemini_schema(item) for item in node]
    if not isinstance(node, dict):
        return node

    out = {}
    for k, v in node.items():
        if k in _GEMINI_TOOL_STRIP:
            continue
        if k == "type" and isinstance(v, list):
            non_null = [t for t in v if t != "null"]
            out["type"] = non_null[0] if non_null else "string"
            if "null" in v:
                out["nullable"] = True
            continue
        if k == "properties" and isinstance(v, dict):
            out["properties"] = {pk: _clean_gemini_schema(pv) for pk, pv in v.items()}
            continue
        out[k] = _clean_gemini_schema(v)
    return out


def _gemini_tools(tools: list) -> list:
    declarations = []
    for tool in tools or []:
        fn = (tool or {}).get("function") or {}
        if not fn.get("name"):
            continue
        params = fn.get("parameters")
        if isinstance(params, dict):
            params = _clean_gemini_schema(params)
        declarations.append(
            {
                "name": fn["name"],
                "description": fn.get("description", ""),
                "parameters": params or {"type": "object", "properties": {}},
            }
        )
    return [{"function_declarations": declarations}] if declarations else []


def call_gemini(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import GEMINI_API_KEY

    if not GEMINI_API_KEY:
        raise UpstreamError("Gemini API key is not configured")

    contents, system = _messages_to_gemini(messages)
    declarations = _gemini_tools(tools)
    if declarations:
        tool_rule = (
            "IMPORTANT: To call any tool, always invoke it via the native function calling API. "
            "Never write 'Called tool ...' as plain text."
        )
        system = f"{system}\n\n{tool_rule}" if system else tool_rule
    body: dict = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}
    if declarations:
        body["tools"] = declarations
    generation: dict = {}
    if temperature is not None:
        generation["temperature"] = temperature
    if max_tokens is not None:
        generation["maxOutputTokens"] = max_tokens
    if generation:
        body["generationConfig"] = generation

    last_error: Exception | None = None
    for name in GEMINI_MODELS:
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{name}"
            f":streamGenerateContent?alt=sse&key={GEMINI_API_KEY}"
        )
        try:
            resp = requests.post(
                url, headers={"Content-Type": "application/json"}, json=body, stream=True, timeout=_timeout()
            )
            if resp.status_code != 200:
                detail = resp.text[:600]
                resp.close()
                last_error = UpstreamError(f"Gemini {name} returned {resp.status_code}: {detail}")
                continue
            call_index = 0
            try:
                for line in resp.iter_lines():
                    if not line:
                        continue
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text.startswith("data:"):
                        continue
                    try:
                        data = json.loads(text[5:].strip())
                    except Exception:
                        continue
                    for candidate in data.get("candidates") or []:
                        for part in (candidate.get("content") or {}).get("parts") or []:
                            if part.get("text"):
                                txt = part["text"]
                                m = _FAKE_TOOL_TEXT_RE.match(txt)
                                if m:
                                    try:
                                        parsed_args = json.loads(m.group(2))
                                    except Exception:
                                        parsed_args = None
                                    if isinstance(parsed_args, dict):
                                        yield {
                                            "tool_call": {
                                                "index": call_index,
                                                "id": f"call_{uuid.uuid4().hex[:12]}",
                                                "type": "function",
                                                "function": {
                                                    "name": m.group(1),
                                                    "arguments": json.dumps(parsed_args),
                                                },
                                            }
                                        }
                                        call_index += 1
                                        continue
                                yield {"content": txt}
                            elif part.get("functionCall"):
                                fn = part["functionCall"]
                                yield {
                                    "tool_call": {
                                        "index": call_index,
                                        "id": f"call_{uuid.uuid4().hex[:12]}",
                                        "type": "function",
                                        "function": {
                                            "name": fn.get("name", ""),
                                            "arguments": json.dumps(fn.get("args") or {}),
                                        },
                                    }
                                }
                                call_index += 1
                        fr = candidate.get("finishReason")
                        if fr == "MAX_TOKENS":
                            yield {"finish_reason": "length"}
                    usage = data.get("usageMetadata")
                    if isinstance(usage, dict):
                        yield {
                            "usage": {
                                "prompt_tokens": usage.get("promptTokenCount", 0),
                                "completion_tokens": usage.get("candidatesTokenCount", 0),
                                "total_tokens": usage.get("totalTokenCount", 0),
                            }
                        }
            finally:
                resp.close()
            return
        except Exception as exc:  # noqa: BLE001 - try the next Gemini model
            last_error = exc
            logger.warning("Gemini %s failed: %s", name, exc)

    raise UpstreamError(f"Gemini unavailable: {last_error}")


def call_omniroute_luna(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import OMNIROUTE_API_KEY

    if not OMNIROUTE_API_KEY:
        raise UpstreamError("OmniRoute API key is not configured")

    if model in (LUNA_OR_MODEL, "openai/gpt-5.6-luna", "openrouter/openai/gpt-5.6-luna"):
        candidates = ("openrouter/openai/gpt-5.6-luna", "cx/gpt-5.6-luna")
    else:
        candidates = LUNA_CANDIDATES

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OMNIROUTE_API_KEY}"}
    last_error: Exception | None = None
    for upstream in candidates:
        payload = _payload(upstream, messages, tools, temperature, max_tokens)
        emitted = False
        try:
            for event in _iter_openai_stream(OMNIROUTE_URL, headers, payload):
                emitted = True
                yield event
            return
        except Exception as exc:  # noqa: BLE001 - fail over between CX and OpenRouter routes
            if emitted:
                raise
            last_error = exc
            logger.warning("OmniRoute %s failed: %s", upstream, exc)

    raise UpstreamError(f"OmniRoute Luna unavailable: {last_error}")


def call_omniroute_particle(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import OMNIROUTE_API_KEY

    if not OMNIROUTE_API_KEY:
        raise UpstreamError("OmniRoute API key is not configured")

    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {OMNIROUTE_API_KEY}"}
    payload = _payload(PARTICLE_UPSTREAM, messages, tools, temperature, max_tokens)
    for event in _iter_openai_stream(OMNIROUTE_URL, headers, payload):
        yield event


def call_tokenharbor(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import TOKENHARBOR_API_KEY, TOKENHARBOR_MODEL

    key = (TOKENHARBOR_API_KEY or "").strip()
    if not key:
        raise UpstreamError("Token Harbor API key is not configured")
    upstream_model = (TOKENHARBOR_MODEL or "deepseek-v4.1-flash:free").strip()
    if model and (":" in model or "flash" in model) and model not in ("deepseek-v4.1-flash-1017",):
        upstream_model = model
    payload = _payload(upstream_model, messages, tools, temperature, max_tokens)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    yield from _iter_openai_stream("https://tokenharbor.ai/v1/chat/completions", headers, payload)


def call_openrouter(messages, tools, temperature=None, max_tokens=None, model=None) -> Iterator[dict]:
    from config import OPENROUTER_API_KEY, OPENROUTER_MODEL

    key = (OPENROUTER_API_KEY or "").strip()
    if not key:
        raise UpstreamError("OpenRouter API key is not configured")
    upstream_model = (OPENROUTER_MODEL or "particle-ai/particle-1:free").strip()
    if model and ("/" in model and not model.startswith("harvis")):
        upstream_model = model
    payload = _payload(upstream_model, messages, tools, temperature, max_tokens)
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {key}"}
    yield from _iter_openai_stream("https://openrouter.ai/api/v1/chat/completions", headers, payload)


PROVIDER_CHAIN = [
    {"name": "dl_deepseek", "func": call_dl_deepseek},
    {"name": "tokenharbor", "func": call_tokenharbor},
    {"name": "openrouter", "func": call_openrouter},
    {"name": "omniroute_luna", "func": call_omniroute_luna},
    {"name": "omniroute_particle", "func": call_omniroute_particle},
    {"name": "groq_120b", "func": call_groq_120b},
    {"name": "groq", "func": call_groq_qwen},
    {"name": "gemini", "func": call_gemini},
]


def chain_for(model: str) -> list:
    """Pick the provider order for a requested HARVIS model id."""
    if model in (
        PARTICLE_MODEL,
        PARTICLE_UPSTREAM,
        "particle-ai/particle-1:free",
    ):
        return [
            {"name": "omniroute_particle", "func": call_omniroute_particle},
            *[p for p in PROVIDER_CHAIN if p["name"] != "omniroute_particle"],
        ]
    if model in (
        LUNA_MODEL,
        LUNA_OR_MODEL,
        "cx/gpt-5.6-luna",
        "openai/gpt-5.6-luna",
        "openrouter/openai/gpt-5.6-luna",
    ):
        return [
            {"name": "omniroute_luna", "func": call_omniroute_luna},
            *[p for p in PROVIDER_CHAIN if p["name"] != "omniroute_luna"],
        ]
    if model == AUTO_MODEL:
        return [
            {"name": "omniroute_luna", "func": call_omniroute_luna},
            *[p for p in PROVIDER_CHAIN if p["name"] != "omniroute_luna"],
        ]
    if model in ("gpt-oss-120b", "groq_120b"):
        return [
            {"name": "groq_120b", "func": call_groq_120b},
            *[p for p in PROVIDER_CHAIN if p["name"] != "groq_120b"],
        ]
    return list(PROVIDER_CHAIN)


def run_chain(
    messages: list,
    tools: list | None = None,
    model: str | None = None,
    temperature=None,
    max_tokens=None,
    chain: list | None = None,
) -> Iterator[dict]:
    """Yield delta events from the first provider that answers.

    If a provider fails before it emits anything, the next one is tried. Once
    output has started the error is raised: a stream cannot change its mind.
    """
    model = model or DEFAULT_MODEL
    tools = tools or []
    messages = rebrand_messages(messages)
    providers = chain if chain is not None else _usable(chain_for(model))
    errors = []

    for provider in providers:
        produced = False
        try:
            for event in provider["func"](
                messages, tools, temperature=temperature, max_tokens=max_tokens, model=model
            ):
                produced = True
                yield event
        except Exception as exc:  # noqa: BLE001
            _status(provider["name"], False)
            logger.warning("Provider %s failed: %s", provider["name"], exc)
            if produced:
                raise
            errors.append(f"{provider['name']}: {exc}")
            continue
        else:
            _status(provider["name"], True)
            yield {"provider": provider["name"]}
            return

    raise UpstreamError("all providers failed: " + " | ".join(errors))


# ── aggregation ───────────────────────────────────────────────────────────────


def collect(events: Iterable[dict]) -> dict:
    """Fold delta events into one OpenAI assistant message."""
    content = []
    reasoning = []
    calls: dict = {}
    usage = None
    provider = None

    for event in events:
        if "content" in event:
            content.append(event["content"])
        elif "reasoning" in event:
            reasoning.append(event["reasoning"])
        elif "usage" in event:
            usage = event["usage"]
        elif "provider" in event:
            provider = event["provider"]
        elif "tool_call" in event:
            call = event["tool_call"]
            index = call.get("index", 0)
            entry = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if call.get("id"):
                entry["id"] = call["id"]
            fn = call.get("function") or {}
            if fn.get("name"):
                entry["name"] = fn["name"]
            if fn.get("arguments"):
                args = fn["arguments"]
                entry["arguments"] += json.dumps(args) if isinstance(args, dict) else str(args)

    message: dict = {"role": "assistant", "content": "".join(content) or None}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        tool_calls = []
        for index in sorted(calls):
            entry = calls[index]
            if not entry["name"]:
                continue
            tool_calls.append(
                {
                    "id": entry["id"] or f"call_{uuid.uuid4().hex[:12]}",
                    "type": "function",
                    "function": {"name": entry["name"], "arguments": entry["arguments"] or "{}"},
                }
            )
        if tool_calls:
            message["tool_calls"] = tool_calls
            if not message["content"]:
                message["content"] = None

    text = message.get("content") or ""
    usage = usage or {
        "prompt_tokens": 0,
        "completion_tokens": max(0, len(text) // 4),
        "total_tokens": max(0, len(text) // 4),
    }
    return {"message": message, "usage": usage, "provider": provider}


def _reasoning_continuation_messages(base_messages: list, reasoning_text: str) -> list:
    """Build a valid user follow-up nudge when a reasoning model stalls with 0 output."""
    tail = reasoning_text.strip()[-1200:]
    nudge = (
        "[System note: Your previous turn spent its entire thinking budget and ended with ZERO output text "
        "and ZERO tool calls. Stop planning in thoughts and immediately emit your next tool call(s) or a "
        "concise reply now.]"
    )
    if tail:
        nudge = f"{nudge}\n\nLast reasoning context:\n{tail}"
    return [*base_messages, {"role": "user", "content": nudge}]


def build_completion(body: dict, chain: list | None = None) -> dict:
    """Non-streaming OpenAI response for a chat completion request."""
    model = requested_model(body)
    messages = body.get("messages") or []
    tools = body.get("tools") or []
    temperature = body.get("temperature")
    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")

    result = collect(
        run_chain(
            messages,
            tools,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            chain=chain,
        )
    )
    message = result["message"]
    for _ in range(2):
        if message.get("content") or message.get("tool_calls") or not message.get("reasoning_content"):
            break
        logger.warning("Bridge completion hit reasoning-only turn (%s); auto-continuing", model)
        messages = _reasoning_continuation_messages(messages, message["reasoning_content"])
        result = collect(
            run_chain(
                messages,
                tools,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                chain=chain,
            )
        )
        message = result["message"]

    finish = "tool_calls" if message.get("tool_calls") else ("stop" if message.get("content") else "length")
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": result["usage"],
    }


def _chunk(model: str, delta: dict, finish_reason=None) -> str:
    return "data: " + json.dumps(
        {
            "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
    ) + "\n\n"


def build_stream(body: dict, chain: list | None = None) -> Iterator[str]:
    """OpenAI SSE chunks for a streaming chat completion request."""
    model = requested_model(body)
    messages = list(body.get("messages") or [])
    tools = body.get("tools") or []
    temperature = body.get("temperature")
    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens")

    yield _chunk(model, {"role": "assistant", "content": ""})
    started_calls: set = set()
    saw_tool_call = False
    saw_content = False
    usage = None
    upstream_finish = None

    for attempt in range(3):
        events = run_chain(
            messages,
            tools,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            chain=chain,
        )
        reasoning_buf: list[str] = []
        upstream_finish = None

        for event in events:
            if "content" in event:
                saw_content = True
                yield _chunk(model, {"content": event["content"]})
            elif "reasoning" in event:
                reasoning_buf.append(event["reasoning"])
                yield _chunk(model, {"reasoning_content": event["reasoning"]})
            elif "usage" in event:
                usage = event["usage"]
            elif "finish_reason" in event:
                upstream_finish = event["finish_reason"]
            elif "tool_call" in event:
                call = event["tool_call"]
                index = call.get("index", 0)
                fn = call.get("function") or {}
                delta: dict = {"index": index}
                if index not in started_calls:
                    started_calls.add(index)
                    delta["id"] = call.get("id") or f"call_{uuid.uuid4().hex[:12]}"
                    delta["type"] = "function"
                    delta["function"] = {"name": fn.get("name", ""), "arguments": fn.get("arguments") or ""}
                else:
                    delta["function"] = {"arguments": fn.get("arguments") or ""}
                saw_tool_call = True
                yield _chunk(model, {"tool_calls": [delta]})

        if saw_content or saw_tool_call or not reasoning_buf or attempt == 2:
            break
        logger.warning(
            "Bridge stream hit reasoning-only turn on %s (%d chars, finish=%s); auto-continuing (retry %d/2)",
            model,
            sum(len(r) for r in reasoning_buf),
            upstream_finish,
            attempt + 1,
        )
        messages = _reasoning_continuation_messages(messages, "".join(reasoning_buf))

    if saw_tool_call:
        finish_reason = "tool_calls"
    elif not saw_content or upstream_finish == "length":
        finish_reason = "length"
    else:
        finish_reason = "stop"
    yield _chunk(model, {}, finish_reason)
    if usage:
        yield "data: " + json.dumps(
            {
                "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
                "object": "chat.completion.chunk",
                "created": int(time.time()),
                "model": model,
                "choices": [],
                "usage": usage,
            }
        ) + "\n\n"
    yield "data: [DONE]\n\n"


def models_payload() -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": item["id"],
                "object": "model",
                "created": 0,
                "owned_by": "harvis",
                "name": item["name"],
            }
            for item in MODEL_CATALOG
        ],
    }


# ── TUI config ────────────────────────────────────────────────────────────────


def _python_executable() -> str:
    candidate = REPO_ROOT / ".venv" / "bin" / "python"
    if candidate.exists():
        return str(candidate)
    return sys.executable


def tui_config(base_url: str = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/v1") -> dict:
    """The OpenCode config HARVIS writes for the TUI."""
    models = {}
    for item in MODEL_CATALOG:
        models[item["id"]] = {
            "name": item["name"],
            "limit": {"context": item["context"], "output": item["output"]},
            "tool_call": True,
        }
    return {
        "$schema": "https://opencode.ai/config.json",
        "model": f"harvis/{DEFAULT_MODEL}",
        "theme": "harvis",
        "provider": {
            "harvis": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "HARVIS Router",
                "options": {"baseURL": base_url, "apiKey": "harvis-local"},
                "models": models,
            }
        },
        "mcp": {
            "harvis-tools": {
                "type": "local",
                "command": [_python_executable(), "-m", "brain.mcp_server"],
                # `-m brain.mcp_server` needs the repo on sys.path: the TUI runs
                # from whatever directory the user opened.
                "cwd": str(REPO_ROOT),
                "environment": {"PYTHONPATH": str(REPO_ROOT)},
                "enabled": True,
                "timeout": 120000,
            }
        },
    }


def ensure_tui_service_config(port: int = TUI_SERVICE_PORT) -> None:
    """Pin the TUI's managed server to a HARVIS-only port (service.json)."""
    TUI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = TUI_CONFIG_DIR / "service.json"
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            existing = {}
    if existing.get("port"):
        return
    existing["port"] = port
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def ensure_tui_cli_config() -> None:
    """Bind Ctrl+N -> new session cleanly in ~/.harvis/tui/cli.json."""
    TUI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = TUI_CONFIG_DIR / "cli.json"
    existing: dict = {}
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            existing = {}

    existing.setdefault("$schema", "https://opencode.ai/v2/cli.json")
    keybinds = dict(existing.get("keybinds") or {})
    keybinds.setdefault("session.new", "ctrl+n,<leader>n")
    # Free ctrl+n from list-navigation defaults so Ctrl+N always opens a new session.
    keybinds.setdefault("dialog.select.next", "down")
    keybinds.setdefault("prompt.autocomplete.next", "down")
    existing["keybinds"] = keybinds
    path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    try:
        path.chmod(0o600)
    except OSError:
        pass


def ensure_tui_config(base_url: str | None = None) -> dict:
    """Write ~/.harvis/opencode.json, keeping any user edits elsewhere."""
    TUI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    ensure_tui_service_config()
    ensure_tui_cli_config()
    desired = tui_config(base_url or f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/v1")

    existing: dict = {}
    if TUI_CONFIG_FILE.exists():
        try:
            existing = json.loads(TUI_CONFIG_FILE.read_text(encoding="utf-8"))
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            logger.warning("ignoring unreadable %s", TUI_CONFIG_FILE)
            existing = {}

    merged = dict(existing)
    merged["$schema"] = existing.get("$schema", desired["$schema"])
    merged.setdefault("theme", desired["theme"])
    provider = dict(existing.get("provider") or {})
    # The local router is opt-in. scripts/sync-env.py removes it, so re-adding it
    # here on every bridge start put dead harvis/* models back in the pickers.
    if os.environ.get("HARVIS_ROUTER_PROVIDER") == "1":
        provider["harvis"] = desired["provider"]["harvis"]
        merged.setdefault("model", desired["model"])
    else:
        provider.pop("harvis", None)
        if str(merged.get("model") or "").startswith("harvis/"):
            merged.pop("model")
    merged["provider"] = provider
    mcp = dict(existing.get("mcp") or {})
    mcp["harvis-tools"] = desired["mcp"]["harvis-tools"]
    merged["mcp"] = mcp

    TUI_CONFIG_FILE.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    return merged


# Plan wording: write_tui_config() == ensure_tui_config()
write_tui_config = ensure_tui_config


# ── HTTP server ───────────────────────────────────────────────────────────────


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "HARVISBridge/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # route through logging, not raw stderr
        logger.debug("bridge: " + fmt, *args)

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str, kind: str = "invalid_request_error") -> None:
        self._send_json(status, {"error": {"message": message, "type": kind}})

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path in ("/health", "/healthz"):
            self._send_json(200, {"status": "ok", "service": "harvis-bridge"})
        elif path in ("/v1/models", "/models"):
            self._send_json(200, models_payload())
        else:
            self._error(404, f"unknown path {path}")

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler API
        path = self.path.split("?", 1)[0]
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._error(404, f"unknown path {path}")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            if not isinstance(body, dict):
                raise ValueError("body must be a JSON object")
        except Exception as exc:  # noqa: BLE001
            self._error(400, f"invalid JSON body: {exc}")
            return

        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for chunk in build_stream(body):
                    self.wfile.write(chunk.encode("utf-8"))
                    self.wfile.flush()
            except Exception as exc:  # noqa: BLE001
                logger.error("stream failed: %s", exc)
                payload = {"error": {"message": str(exc), "type": "upstream_error"}}
                self.wfile.write(("data: " + json.dumps(payload) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
            self.close_connection = True
            return

        try:
            self._send_json(200, build_completion(body))
        except Exception as exc:  # noqa: BLE001
            logger.error("completion failed: %s", exc)
            self._error(502, str(exc), "upstream_error")


def make_server(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), BridgeHandler)
    server.daemon_threads = True
    return server


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    server = make_server(host, port)
    logger.info("HARVIS bridge listening on http://%s:%s", host, port)
    ensure_tui_config(f"http://{host}:{port}/v1")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def health_url(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> str:
    return f"http://{host}:{port}/health"


def is_running(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 0.6) -> bool:
    try:
        return requests.get(health_url(host, port), timeout=timeout).status_code == 200
    except Exception:
        return False


def start_background(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Start the bridge in a daemon thread (used by the interactive launcher)."""
    server = make_server(host, port)
    thread = threading.Thread(target=server.serve_forever, name="harvis-bridge", daemon=True)
    thread.start()
    logger.info("HARVIS bridge started in-process on http://%s:%s", host, port)
    return server


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    serve(port=int(os.environ.get("HARVIS_BRIDGE_PORT", DEFAULT_PORT)))
