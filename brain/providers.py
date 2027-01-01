import json
import os
import re
import requests
import logging
from config import (
    USER_NAME,
    GEMINI_API_KEY,
    POLLINATIONS_API_KEY,
    GROQ_API_KEY,
    OPENROUTER_API_KEY,
    OPENROUTER_MODEL,
    CEREBRAS_API_KEY,
    MISTRAL_API_KEY,
    COHERE_API_KEY,
    OMNIROUTE_API_KEY,
    OPUS_PROXY_API_KEY,
    TOKENHARBOR_API_KEY,
    TOKENHARBOR_MODEL,
    DIRECTIONALLY_LOCAL_API_KEY,
    personalize,
)
from tools.registry import get_all_tools_schema
from brain.prompts import SYSTEM_PROMPT as DEFAULT_SYSTEM_PROMPT

logger = logging.getLogger("harvis.providers")

# Helper to map standard tools schema to OpenAI/Cohere format
def get_openai_tools():
    """Tool schemas sent on EVERY model call (~16k characters for all 30 tools). Set
    HARVIS_TOOLS_EXCLUDE=timer,send_telegram,... to drop tools you never need and shorten every prompt."""
    skip = {n.strip() for n in os.environ.get("HARVIS_TOOLS_EXCLUDE", "").split(",") if n.strip()}
    return [{"type": "function", "function": t} for t in get_all_tools_schema() if t.get("name") not in skip]

# Mapper functions for history
def map_history_to_gemini(history):
    contents = []
    awaiting_tool_response = False
    for msg in history:
        role = msg["role"]
        content = msg["content"]
        
        # Handle structured vision content list/dict
        if isinstance(content, list):
            # List of OpenAI-style parts: [{"type": "text", "text": ...}, {"type": "image_url", "image_url": {"url": "data:..."}}]
            parts = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        parts.append({"text": item.get("text", "")})
                    elif item.get("type") == "image_url":
                        url = item.get("image_url", {}).get("url", "")
                        if "base64," in url:
                            header, b64_data = url.split("base64,", 1)
                            mime_type = header.split(";")[0].replace("data:", "") or "image/jpeg"
                            parts.append({
                                "inline_data": {
                                    "mime_type": mime_type,
                                    "data": b64_data
                                }
                            })
            if role == "user":
                contents.append({"role": "user", "parts": parts})
                awaiting_tool_response = False
            continue

        is_json = False
        parsed_content = None
        if isinstance(content, str) and (content.startswith("{") or content.startswith("[")):
            try:
                parsed_content = json.loads(content)
                is_json = True
            except Exception:
                pass
                
        if role == "user":
            text_val = content if isinstance(content, str) else str(content)
            contents.append({"role": "user", "parts": [{"text": text_val}]})
            awaiting_tool_response = False
        elif role == "assistant":
            if is_json and isinstance(parsed_content, dict):
                if parsed_content.get("type") == "tool_call" and parsed_content.get("tool_name") is not None:
                    # Gemini requires thoughtSignature on functionCall parts.
                    # If absent (e.g. from prior model turn), format as text to prevent 400 INVALID_ARGUMENT.
                    sig = parsed_content.get("thought_signature")
                    if sig:
                        part = {
                            "functionCall": {
                                "name": parsed_content["tool_name"],
                                "args": parsed_content.get("tool_args", {})
                            },
                            "thoughtSignature": sig
                        }
                        contents.append({
                            "role": "model",
                            "parts": [part]
                        })
                        awaiting_tool_response = True
                    else:
                        tool_desc = f"Calling tool {parsed_content['tool_name']} with args {json.dumps(parsed_content.get('tool_args', {}))}"
                        contents.append({
                            "role": "model",
                            "parts": [{"text": tool_desc}]
                        })
                        awaiting_tool_response = False
                else:
                    contents.append({"role": "model", "parts": [{"text": parsed_content.get("content", "")}]})
                    awaiting_tool_response = False
            else:
                text_val = content if isinstance(content, str) else str(content)
                contents.append({"role": "model", "parts": [{"text": text_val}]})
                awaiting_tool_response = False
        elif role == "tool":
            if awaiting_tool_response and is_json and isinstance(parsed_content, dict) and parsed_content.get("tool_name") is not None:
                contents.append({
                    "role": "user",
                    "parts": [{
                        "functionResponse": {
                            "name": parsed_content["tool_name"],
                            "response": {"result": parsed_content.get("result", "")}
                        }
                    }]
                })
                awaiting_tool_response = False
            else:
                raw_out = content
                if is_json and isinstance(parsed_content, dict):
                    raw_out = parsed_content.get("result", content)
                contents.append({
                    "role": "user",
                    "parts": [{"text": f"[Tool Output]: {str(raw_out)[:4000]}"}]
                })
                awaiting_tool_response = False
    return contents

def map_history_to_openai(history, system_prompt=None):
    messages = [{"role": "system", "content": system_prompt or DEFAULT_SYSTEM_PROMPT}]
    active_tool_call_id = None
    for idx, msg in enumerate(history):
        role = msg["role"]
        content = msg["content"]
        
        # Handle structured vision content list/dict directly
        if isinstance(content, list) or isinstance(content, dict):
            # In OpenAI format, multimodal content is directly passed as a list of dict parts
            content_val = content if isinstance(content, list) else content.get("content", str(content))
            if role == "user":
                messages.append({"role": "user", "content": content_val})
                active_tool_call_id = None
            elif role == "assistant":
                messages.append({"role": "assistant", "content": str(content)})
                active_tool_call_id = None
            continue

        is_json = False
        parsed_content = None
        if isinstance(content, str) and (content.startswith("{") or content.startswith("[")):
            try:
                parsed_content = json.loads(content)
                is_json = True
            except Exception:
                pass
                
        if role == "user":
            messages.append({"role": "user", "content": content})
            active_tool_call_id = None
        elif role == "assistant":
            if is_json and isinstance(parsed_content, dict):
                if parsed_content.get("type") == "tool_call" and parsed_content.get("tool_name") is not None:
                    active_tool_call_id = f"call_{idx}"
                    messages.append({
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": active_tool_call_id,
                            "type": "function",
                            "function": {
                                "name": parsed_content["tool_name"],
                                "arguments": json.dumps(parsed_content.get("tool_args", {}))
                            }
                        }]
                    })
                else:
                    messages.append({"role": "assistant", "content": parsed_content.get("content", "")})
                    active_tool_call_id = None
            else:
                messages.append({"role": "assistant", "content": content})
                active_tool_call_id = None
        elif role == "tool":
            # Conversation windows can begin with a historical tool result. It
            # has no matching assistant tool-call, so providers correctly reject
            # it; omit it rather than sending an invalid message sequence.
            if not active_tool_call_id:
                continue
            tool_name = "unknown_tool"
            if is_json and isinstance(parsed_content, dict) and parsed_content.get("tool_name") is not None:
                tool_name = parsed_content["tool_name"]
                tool_result = parsed_content.get("result", "")
            else:
                tool_result = content
                if isinstance(content, str):
                    match = re.search(r"Tool `([a-zA-Z0-9_]+)` returned:", content)
                    if match:
                        tool_name = match.group(1)
                
            messages.append({
                "role": "tool",
                "tool_call_id": active_tool_call_id,
                "name": tool_name,
                "content": json.dumps(tool_result) if not isinstance(tool_result, str) else tool_result
            })
            active_tool_call_id = None
    return messages

def parse_tool_arguments(raw):
    """OpenAI-compatible servers send arguments as a JSON string; some local
    proxies send an already-decoded object. Empty/invalid values become {}."""
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def accumulate_stream_arguments(existing: str, chunk) -> str:
    """Merge one streamed tool-call arguments delta into a JSON string."""
    if chunk is None or chunk == "":
        return existing
    if isinstance(chunk, dict):
        merged = parse_tool_arguments(existing)
        merged.update(chunk)
        return json.dumps(merged)
    if not isinstance(chunk, str):
        chunk = str(chunk)
    if not existing:
        return chunk
    # If we already stored a complete object, merge rather than concatenate.
    if existing.lstrip().startswith("{") and chunk.lstrip().startswith("{"):
        merged = parse_tool_arguments(existing)
        extra = parse_tool_arguments(chunk)
        if extra:
            merged.update(extra)
            return json.dumps(merged)
    return existing + chunk


def extract_tool_call_from_text(text: str) -> dict | None:
    """Parse text outputs where an LLM outputted raw tool markup (XML or JSON) instead of native tool_calls."""
    if not text or not isinstance(text, str):
        return None

    def normalize_args(tool_name: str, args: dict) -> dict:
        if tool_name == "shell_exec":
            if "command" in args and "cmd" not in args:
                args["cmd"] = args.pop("command")
        elif tool_name == "update_task":
            if "checklist" in args and "content" not in args:
                args["content"] = args.pop("checklist")
        elif tool_name in ("read_file", "edit_file", "file_op"):
            if "file" in args and "path" not in args:
                args["path"] = args.pop("file")
        return args

    # Find all blocks matching <tool_call>...</tool_call>, <tool>...</tool>, or <invoke>...</invoke>
    blocks = re.findall(r"<(?:tool_call|tool|invoke)[^>]*>(.*?)(?:</(?:tool_call|tool|invoke)>|$)", text, re.DOTALL | re.IGNORECASE)

    # If no tags found, try checking for direct JSON object
    if not blocks:
        json_match = re.search(r"{\s*\"(?:name|tool_name|function)\"\s*:\s*\"([a-zA-Z0-9_]+)\"\s*,\s*\"(?:arguments|args|parameters)\"\s*:\s*({.*?})\s*}", text, re.DOTALL)
        if json_match:
            try:
                name = json_match.group(1)
                args = json.loads(json_match.group(2))
                return {"tool_name": name, "tool_args": normalize_args(name, args), "extra_calls": []}
            except Exception:
                pass
        return None

    extracted_calls = []
    for block in blocks:
        block = block.strip()
        if not block:
            continue

        # 1. JSON inside block?
        try:
            json_m = re.search(r"({.*})", block, re.DOTALL)
            if json_m:
                data = json.loads(json_m.group(1))
                name = data.get("name") or data.get("tool_name") or data.get("function")
                args = data.get("arguments") or data.get("args") or data.get("parameters") or {}
                if name:
                    extracted_calls.append({"tool_name": name, "tool_args": normalize_args(name, parse_tool_arguments(args))})
                    continue
        except Exception:
            pass

        # 2. XML function tag: <function=name>, <function name="...">, <name>...</name>, <invoke name="...">
        fn_name = None
        fn_m = re.search(r"<function[=:\s]+(?:function=)?[\"']?([a-zA-Z0-9_]+)[\"']?>", block, re.IGNORECASE)
        if fn_m:
            fn_name = fn_m.group(1)
        else:
            name_m = re.search(r"<name>([a-zA-Z0-9_]+)</name>", block, re.IGNORECASE)
            if name_m:
                fn_name = name_m.group(1)
            else:
                invoke_m = re.search(r"<invoke[=:\s]+[\"']?([a-zA-Z0-9_]+)[\"']?>", block, re.IGNORECASE)
                if invoke_m:
                    fn_name = invoke_m.group(1)

        if fn_name:
            args = {}
            # Check for <parameter=key>val</parameter> or <parameter name="key">val</parameter>
            for pm in re.finditer(r"<parameter(?:[=:\s]+[\"']?| name=[\"'])([a-zA-Z0-9_]+)[\"']?>(.*?)(?:</parameter>|$)", block, re.DOTALL | re.IGNORECASE):
                p_val = pm.group(2).strip()
                if (p_val.startswith("{") and p_val.endswith("}")) or (p_val.startswith("[") and p_val.endswith("]")):
                    try:
                        p_val = json.loads(p_val)
                    except Exception:
                        pass
                args[pm.group(1)] = p_val

            # Check for direct child tags like <command>val</command>, <cmd>val</cmd>, <content>val</content>, <checklist>val</checklist>
            for tm in re.finditer(r"<([a-zA-Z0-9_]+)>(.*?)(?:</\1>|$)", block, re.DOTALL):
                tag_name = tm.group(1)
                if tag_name not in ("tool_call", "tool", "function", "name", "parameter", "args", "arguments"):
                    if tag_name not in args:
                        t_val = tm.group(2).strip()
                        if (t_val.startswith("{") and t_val.endswith("}")) or (t_val.startswith("[") and t_val.endswith("]")):
                            try:
                                t_val = json.loads(t_val)
                            except Exception:
                                pass
                        args[tag_name] = t_val

            extracted_calls.append({"tool_name": fn_name, "tool_args": normalize_args(fn_name, args)})

    if extracted_calls:
        first = extracted_calls[0]
        first["extra_calls"] = extracted_calls[1:] if len(extracted_calls) > 1 else []
        return first

    return None


# Normalizers

def _collect_extra_calls(by_index):
    """Every completed tool call after the first, so a reply can carry a batch."""
    calls = []
    for idx in sorted(by_index.keys()):
        tb = by_index[idx]
        if tb["name"]:
            calls.append({"tool_name": tb["name"], "tool_args": parse_tool_arguments(tb["arguments"])})
    return calls[1:]


def normalize_openai(response_json):
    choice = response_json["choices"][0]
    message = choice["message"]
    if "tool_calls" in message and message["tool_calls"]:
        tool_call = message["tool_calls"][0]
        args = parse_tool_arguments(tool_call["function"].get("arguments", {}))
        extra = []
        for tc in message["tool_calls"][1:]:
            fn = tc.get("function", {})
            if fn.get("name"):
                extra.append({"tool_name": fn["name"], "tool_args": parse_tool_arguments(fn.get("arguments", {}))})
        return {
            "type": "tool_call",
            "content": None,
            "tool_name": tool_call["function"]["name"],
            "tool_args": args,
            "extra_calls": extra,
        }
    else:
        content = message.get("content") or ""
        text_tc = extract_tool_call_from_text(content)
        if text_tc:
            return {
                "type": "tool_call",
                "content": None,
                "tool_name": text_tc["tool_name"],
                "tool_args": text_tc["tool_args"]
            }
        return {
            "type": "text",
            "content": content,
            "tool_name": None,
            "tool_args": None
        }

# Provider Calls
def call_gemini(history, system_prompt=None, stream_callback=None, **kwargs):
    if not GEMINI_API_KEY:
        raise ValueError("Gemini API key is not configured.")
        
    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemini-3.5-flash"]
    contents = map_history_to_gemini(history)
    
    payload = {
        "systemInstruction": {"parts": [{"text": system_prompt or DEFAULT_SYSTEM_PROMPT}]},
        "contents": contents,
        "tools": [{
            "function_declarations": get_all_tools_schema()
        }]
    }
    
    headers = {"Content-Type": "application/json"}
    last_err = None

    for model_name in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={GEMINI_API_KEY}"
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=20)
            if response.status_code == 200:
                res_json = response.json()
                try:
                    parts = res_json["candidates"][0]["content"]["parts"]
                except (KeyError, IndexError):
                    raise RuntimeError(f"Unexpected Gemini response structure: {res_json}")
                    
                # Check for functionCall
                for part in parts:
                    if "functionCall" in part:
                        return {
                            "type": "tool_call",
                            "content": None,
                            "tool_name": part["functionCall"]["name"],
                            "tool_args": part["functionCall"].get("args", {}),
                            "thought_signature": part.get("thoughtSignature"),
                            "routed_model": model_name
                        }
                        
                # Fallback to text
                for part in parts:
                    if "text" in part:
                        text_content = part["text"]
                        if stream_callback:
                            try:
                                stream_callback(text_content)
                            except Exception:
                                pass
                        return {
                            "type": "text",
                            "content": text_content,
                            "tool_name": None,
                            "tool_args": None,
                            "routed_model": model_name
                        }
                        
                return {"type": "text", "content": "", "tool_name": None, "tool_args": None, "routed_model": model_name}
            elif response.status_code in (429, 503):
                logger.warning(f"Gemini {model_name} returned status {response.status_code}, trying next model in chain...")
                last_err = RuntimeError(f"Gemini API failed with status {response.status_code}: {response.text}")
                continue
            else:
                raise RuntimeError(f"Gemini API failed with status {response.status_code}: {response.text}")
        except requests.exceptions.Timeout:
            logger.warning(f"Gemini {model_name} timed out, trying next model in chain...")
            last_err = RuntimeError(f"Gemini {model_name} timed out")
            continue

    raise last_err or RuntimeError("All Gemini models exhausted")

def call_pollinations(history, system_prompt=None, stream_callback=None, enable_tools=True, model="openai/gpt-5.3-codex", extra_tools=None, **kwargs):
    if not POLLINATIONS_API_KEY:
        raise ValueError("Pollinations API key is not configured.")
        
    url = "https://gen.pollinations.ai/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)
    
    payload = {
        "model": model,
        "messages": messages,
    }
    if enable_tools:
        tools = get_openai_tools()
        if extra_tools:
            tools = list(tools) + [
                {"type": "function", "function": t} for t in extra_tools
                if t.get("name") not in {x["function"]["name"] for x in tools}
            ]
        payload["tools"] = tools

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {POLLINATIONS_API_KEY}"
    }
    
    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=30)
    text = (res.get("content") or "").strip()
    if "doesn't have enough credits" in text or "enter.pollinations.ai" in text or "top up" in text.lower():
        raise RuntimeError(f"Pollinations credit balance exhausted: {text}")
    res["routed_model"] = model
    return res


def call_directionally_local(history, system_prompt=None, stream_callback=None, enable_tools=True,
                             extra_tools=None, model="deepseek/deepseek-v4.1-flash-1017", **kwargs):
    """Calls Directionally Local endpoint with multi-account pooling (DeepSeek V4.1 Flash / GPT-6)."""
    from config import get_dl_accounts
    accounts = get_dl_accounts()
    if not accounts:
        raise ValueError("Directionally Local API key is not configured.")

    url = "https://free.directionallylocal.com/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt or DEFAULT_SYSTEM_PROMPT)

    payload = {
        "model": model,
        "messages": messages,
    }

    if enable_tools:
        available_tools = get_openai_tools()
        if extra_tools:
            available_tools = available_tools + [
                {"type": "function", "function": t} for t in extra_tools
            ]
        if available_tools:
            payload["tools"] = available_tools

    def _clean_dl_banner(res_dict):
        if isinstance(res_dict.get("content"), str) and res_dict["content"].startswith("[dl.new]"):
            res_dict["content"] = re.sub(r"^\[dl\.new\][^\n]*\n+", "", res_dict["content"]).strip()
        return res_dict

    last_exc = None
    tried_accounts = []
    for acc in accounts:
        key = acc["apiKey"]
        login = acc.get("login", "unknown")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}"
        }

        try:
            res = _clean_dl_banner(
                call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=60)
            )
            res["routed_model"] = model
            res["account"] = login
            if tried_accounts:
                res["account_switched"] = {"from": tried_accounts[-1]["login"], "to": login}
            return res
        except Exception as e:
            err_msg = str(e)
            if "401" in err_msg or "invalid_token" in err_msg:
                # Force refresh token and retry once for this account
                refreshed_accs = get_dl_accounts(force_refresh=True)
                matching = next((a for a in refreshed_accs if a.get("login") == login), None)
                if matching and matching["apiKey"] != key:
                    headers["Authorization"] = f"Bearer {matching['apiKey']}"
                    try:
                        res = _clean_dl_banner(
                            call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=60)
                        )
                        res["routed_model"] = model
                        res["account"] = login
                        if tried_accounts:
                            res["account_switched"] = {"from": tried_accounts[-1]["login"], "to": login}
                        return res
                    except Exception as retry_err:
                        err_msg = str(retry_err)

            tried_accounts.append({"login": login, "error": err_msg})
            if "basic_limit" in err_msg or "402" in err_msg:
                logger.info(f"Directionally Local account '{login}' quota/tier limit reached. Failing over to next account...")
                last_exc = e
                continue
            else:
                last_exc = e
                break

    raise RuntimeError(f"All Directionally Local accounts exhausted: {last_exc}")


def call_dl_deepseek(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    """Primary reasoning & agentic call to DeepSeek V4.1 Flash via Directionally Local."""
    return call_directionally_local(history, system_prompt=system_prompt, stream_callback=stream_callback,
                                    enable_tools=enable_tools, extra_tools=extra_tools,
                                    model="deepseek/deepseek-v4.1-flash-1017", **kwargs)


def call_dl_sol(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    """Primary reasoning call to GPT-6.1 Sol."""
    return call_directionally_local(history, system_prompt=system_prompt, stream_callback=stream_callback,
                                    enable_tools=enable_tools, extra_tools=extra_tools, model="gpt-6.1-sol", **kwargs)


def call_dl_luna(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    """Primary agentic call to GPT-6 Luna."""
    return call_directionally_local(history, system_prompt=system_prompt, stream_callback=stream_callback,
                                    enable_tools=enable_tools, extra_tools=extra_tools, model="gpt-6-luna", **kwargs)


def call_pollinations_codex(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    return call_pollinations(history, system_prompt=system_prompt, stream_callback=stream_callback,
                             enable_tools=enable_tools, model="openai/gpt-5.3-codex", extra_tools=extra_tools, **kwargs)


def call_pollinations_astra(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    return call_pollinations(history, system_prompt=system_prompt, stream_callback=stream_callback,
                             enable_tools=enable_tools, model="openai/gpt-6-astra", extra_tools=extra_tools, **kwargs)


def call_pollinations_sol(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    return call_pollinations(history, system_prompt=system_prompt, stream_callback=stream_callback,
                             enable_tools=enable_tools, model="openai/gpt-6.1-sol", extra_tools=extra_tools, **kwargs)

def call_openai_compatible(url, headers, payload, stream_callback=None, timeout=25):
    # `timeout` was used as connect AND read limit. A slow first token or a long tool-call
    # payload (a whole file in one call) then failed over mid-answer. Keep connect short, read long.
    if isinstance(timeout, (int, float)):
        timeout = (min(20, timeout), max(timeout, 120))
    """Generic OpenAI SSE streaming wrapper supporting real-time token streaming and tool calls."""
    use_stream = stream_callback is not None
    payload["stream"] = use_stream

    if not use_stream:
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"API request to {url} failed with status {response.status_code}: {response.text}")
        return normalize_openai(response.json())

    response = requests.post(url, headers=headers, json=payload, stream=True, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"Streaming API request to {url} failed with status {response.status_code}: {response.text}")

    accumulated_content = ""
    tool_calls_by_index = {}
    in_think = False

    for line in response.iter_lines():
        if not line:
            continue
        line_str = line.decode("utf-8", errors="replace")
        if not line_str.startswith("data: "):
            continue
        data_str = line_str[6:].strip()
        if data_str == "[DONE]":
            break
        try:
            data = json.loads(data_str)
            choices = data.get("choices", [])
            if not choices:
                continue
            delta = choices[0].get("delta", {})

            reasoning_chunk = delta.get("reasoning_content") or delta.get("reasoning") or delta.get("thought")
            content_chunk = delta.get("content")

            if reasoning_chunk:
                if not in_think:
                    in_think = True
                    accumulated_content += "<think>"
                    if stream_callback:
                        try:
                            stream_callback("<think>")
                        except Exception:
                            break

                accumulated_content += reasoning_chunk
                if stream_callback:
                    try:
                        stream_callback(reasoning_chunk)
                    except Exception:
                        break

            if content_chunk:
                if in_think:
                    in_think = False
                    accumulated_content += "</think>"
                    if stream_callback:
                        try:
                            stream_callback("</think>")
                        except Exception:
                            break

                accumulated_content += content_chunk
                lower_acc = accumulated_content.lower()
                if "doesn't have enough credits" in lower_acc or "enter.pollinations.ai" in lower_acc or "top-up?ref=" in lower_acc:
                    raise RuntimeError(f"Provider credit balance exhausted: {accumulated_content.strip()}")

                if stream_callback:
                    try:
                        stream_callback(content_chunk)
                    except Exception:
                        break

            tool_calls = delta.get("tool_calls")
            if tool_calls and isinstance(tool_calls, list):
                for tc in tool_calls:
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_by_index:
                        tool_calls_by_index[idx] = {"id": "", "name": "", "arguments": ""}
                    entry = tool_calls_by_index[idx]
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        entry["name"] = fn["name"]
                    if "arguments" in fn and fn["arguments"] is not None:
                        entry["arguments"] = accumulate_stream_arguments(
                            entry["arguments"], fn["arguments"]
                        )
        except Exception:
            pass

    if in_think:
        accumulated_content += "</think>"
        if stream_callback:
            try:
                stream_callback("</think>")
            except Exception:
                pass

    # Pick the first valid completed tool call
    for idx in sorted(tool_calls_by_index.keys()):
        tb = tool_calls_by_index[idx]
        if tb["name"]:
            parsed_args = parse_tool_arguments(tb["arguments"])
            return {
                "type": "tool_call",
                "content": None,
                "tool_name": tb["name"],
                "tool_args": parsed_args,
                "extra_calls": _collect_extra_calls(tool_calls_by_index),
            }

    return {
        "type": "text",
        "content": accumulated_content,
        "tool_name": None,
        "tool_args": None
    }


def call_groq_120b(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    """Frontier open model (OpenAI GPT-OSS 120B) via ultra-fast Groq LPU (~0.8s latency)."""
    if not GROQ_API_KEY:
        raise ValueError("Groq API key is not configured.")
        
    url = "https://api.groq.com/openai/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)
    
    core_tool_names = {
        "shell_exec", "file_op", "list_dir", "system_info", "open_app", "open_url",
        "web_search", "weather", "send_telegram", "ask_telegram", "desktop_aim", "screenshot_and_analyze",
        "volume_control", "battery_status", "clipboard"
    }
    all_tools = get_openai_tools()
    focused_tools = [t for t in all_tools if t.get("function", {}).get("name") in core_tool_names]
    if extra_tools:
        focused_tools = focused_tools + [{"type": "function", "function": t} for t in extra_tools]
    
    payload = {
        "model": "openai/gpt-oss-120b",
        "messages": messages,
        "max_tokens": 800,
    }
    if enable_tools and focused_tools:
        payload["tools"] = focused_tools
    
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {GROQ_API_KEY}"
    }
    
    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=25)
    res["routed_model"] = "openai/gpt-oss-120b"
    return res


def call_groq(history, system_prompt=None, stream_callback=None, enable_tools=True, extra_tools=None, **kwargs):
    if not GROQ_API_KEY:
        raise ValueError("Groq API key is not configured.")
        
    url = "https://api.groq.com/openai/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)
    
    core_tool_names = {
        "shell_exec", "file_op", "list_dir", "system_info", "open_app", "open_url",
        "web_search", "weather", "send_telegram", "ask_telegram", "desktop_aim", "screenshot_and_analyze",
        "volume_control", "battery_status", "clipboard"
    }
    all_tools = get_openai_tools()
    focused_tools = [t for t in all_tools if t.get("function", {}).get("name") in core_tool_names]
    if extra_tools:
        focused_tools = focused_tools + [{"type": "function", "function": t} for t in extra_tools]
    
    payload = {
        "model": "qwen/qwen3.8-27b",
        "messages": messages,
        "max_tokens": 800,
    }
    if enable_tools and focused_tools:
        payload["tools"] = focused_tools
    
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {GROQ_API_KEY}"
    }
    
    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=20)
    res["routed_model"] = "qwen/qwen3.8-27b"
    return res


def call_opencode_server(history, system_prompt=None, stream_callback=None, enable_tools=True, model=None, extra_tools=None, **kwargs):
    """Route a turn through the local harvis-tui OpenCode server (zero API keys required).

    Uses ~/.harvis/tui/service.json (port + password) and the built-in OpenCode
    free models (default: opencode/deepseek-v4.1-flash-free). Raises cleanly so
    brain/router.py falls back to external providers if the server is offline or
    hits a free-tier limit.
    """
    import base64
    import time
    import urllib.request
    from pathlib import Path

    if os.getenv("HARVIS_DISABLE_OPENCODE_PROVIDER", "").strip() in ("1", "true", "yes"):
        raise RuntimeError("OpenCode server provider disabled by HARVIS_DISABLE_OPENCODE_PROVIDER.")

    svc_path = Path(os.path.expanduser("~/.harvis/tui/service.json"))
    if not svc_path.exists():
        raise RuntimeError("OpenCode service.json not found (harvis-tui not started).")

    try:
        svc = json.loads(svc_path.read_text(encoding="utf-8"))
        port = int(svc.get("port") or 18791)
        password = str(svc.get("password") or "")
    except Exception as exc:
        raise RuntimeError(f"Could not read OpenCode service.json: {exc}") from exc

    model_spec = model or os.getenv("HARVIS_OPENCODE_MODEL", "opencode/deepseek-v4.1-flash-free")
    if "/" in model_spec:
        provider_id, model_id = model_spec.split("/", 1)
    else:
        provider_id, model_id = "opencode", model_spec

    # Build a compact prompt from the latest user turn (plus brief history if present).
    latest_user = ""
    context_lines = []
    for msg in history[-8:]:
        role = msg.get("role")
        content = msg.get("content")
        text = content if isinstance(content, str) else ""
        if not text:
            continue
        if role == "user":
            latest_user = text
            context_lines.append(f"User: {text}")
        elif role == "assistant":
            context_lines.append(f"Assistant: {text[:1500]}")

    prompt_text = "\n\n".join(context_lines) if len(context_lines) > 1 else (latest_user or "")
    if not prompt_text.strip():
        raise RuntimeError("No text prompt to send to OpenCode server.")

    auth = base64.b64encode(f"opencode:{password}".encode("utf-8")).decode("ascii")
    base = f"http://127.0.0.1:{port}"
    headers = {
        "Authorization": f"Basic {auth}",
        "Content-Type": "application/json",
        "accept": "application/json",
    }
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _req(method, path, body=None, timeout=15):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8") or "{}"
            return json.loads(raw)

    try:
        created = _req(
            "POST",
            "/api/session",
            {
                "title": "HARVIS Telegram Turn",
                "model": {"providerID": provider_id, "id": model_id},
            },
            timeout=6,
        )
    except Exception as exc:
        raise RuntimeError(f"OpenCode server unreachable on 127.0.0.1:{port}: {exc}") from exc

    sid = (created.get("data") or {}).get("id")
    if not sid:
        raise RuntimeError("OpenCode server did not return a session id.")

    try:
        _req("POST", f"/api/session/{sid}/prompt", {"text": prompt_text}, timeout=15)

        deadline = time.time() + float(os.getenv("HARVIS_OPENCODE_TIMEOUT", "90"))
        text_out = ""
        reasoning_out = ""
        while time.time() < deadline:
            time.sleep(0.8)
            msgs = (_req("GET", f"/api/session/{sid}/message?limit=12", timeout=10).get("data") or [])
            asst_msgs = [m for m in msgs if isinstance(m, dict) and m.get("type") == "assistant"]
            if not asst_msgs:
                continue
            # API returns newest first; check the newest assistant message.
            latest = asst_msgs[0]
            if latest.get("error"):
                raise RuntimeError(f"OpenCode error: {latest.get('error')}")
            parts = latest.get("content") or []
            cur_text = "".join(
                str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
            ).strip()
            cur_reason = "".join(
                str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "reasoning"
            ).strip()
            has_tool = any(isinstance(p, dict) and p.get("type") == "tool" for p in parts)
            completed = bool((latest.get("time") or {}).get("completed"))
            finish = latest.get("finish")

            if completed and (finish == "stop" or (cur_text and not has_tool)):
                text_out = cur_text
                reasoning_out = cur_reason
                break

        if not text_out:
            raise RuntimeError("OpenCode server timed out or returned empty content.")

        lower_text = text_out.lower()
        if "used today's free messages" in lower_text or "freeusagelimiterror" in lower_text:
            raise RuntimeError(f"OpenCode free limit reached: {text_out[:120]}")

        if stream_callback:
            try:
                stream_callback(text_out)
            except Exception:
                pass

        return {
            "content": text_out,
            "reasoning_content": reasoning_out or None,
            "tool_call": None,
            "tool_args": None,
            "routed_model": f"{provider_id}/{model_id}",
        }
    finally:
        try:
            _req("DELETE", f"/api/session/{sid}", timeout=5)
        except Exception:
            pass


def call_tokenharbor(history, system_prompt=None, stream_callback=None, enable_tools=True, model=None, extra_tools=None, **kwargs):
    """Token Harbor OpenAI-compatible endpoint (e.g. deepseek-v4.1-flash:free, mimo-v2.6-flash:free)."""
    if not TOKENHARBOR_API_KEY:
        raise ValueError("Token Harbor API key is not configured.")

    url = "https://tokenharbor.ai/v1/chat/completions"
    chosen_model = model or TOKENHARBOR_MODEL or "deepseek-v4.1-flash:free"
    messages = map_history_to_openai(history, system_prompt)

    tools = get_openai_tools()
    if extra_tools:
        tools = tools + [{"type": "function", "function": t} for t in extra_tools]

    payload = {
        "model": chosen_model,
        "messages": messages,
    }
    if enable_tools and tools:
        payload["tools"] = tools

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {TOKENHARBOR_API_KEY}",
    }

    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=60)
    res["routed_model"] = chosen_model
    return res


def call_openrouter(history, system_prompt=None, stream_callback=None, enable_tools=True, model=None, extra_tools=None, **kwargs):
    """OpenRouter OpenAI-compatible endpoint (defaults to particle-ai/particle-1:free)."""
    if not OPENROUTER_API_KEY:
        raise ValueError("OpenRouter API key is not configured.")

    url = "https://openrouter.ai/api/v1/chat/completions"
    chosen_model = model or OPENROUTER_MODEL or "particle-ai/particle-1:free"
    messages = map_history_to_openai(history, system_prompt)

    tools = get_openai_tools()
    if extra_tools:
        tools = tools + [{"type": "function", "function": t} for t in extra_tools]

    payload = {
        "model": chosen_model,
        "messages": messages,
    }
    if enable_tools and tools:
        payload["tools"] = tools

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
        "HTTP-Referer": "https://harvis.local",
        "X-Title": "HARVIS Assistant",
    }

    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=60)
    res["routed_model"] = chosen_model
    return res


def call_cerebras(history, system_prompt=None, stream_callback=None):
    if not CEREBRAS_API_KEY:
        raise ValueError("Cerebras API key is not configured.")
        
    url = "https://api.cerebras.ai/v1/chat/completions"
    messages = map_history_to_openai(history[-10:], system_prompt)
    
    payload = {
        "model": "llama3.1-8b",
        "messages": messages
    }
    
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {CEREBRAS_API_KEY}"
    }
    
    return call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=15)


def call_mistral(history, system_prompt=None, stream_callback=None):
    if not MISTRAL_API_KEY:
        raise ValueError("Mistral API key is not configured.")
        
    url = "https://api.mistral.ai/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)
    
    payload = {
        "model": "mistral-small-latest",
        "messages": messages,
        "tools": get_openai_tools()
    }
    
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {MISTRAL_API_KEY}"
    }
    
    return call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=20)

def call_cohere(history, system_prompt=None):
    if not COHERE_API_KEY:
        raise ValueError("Cohere API key is not configured.")
        
    url = "https://api.cohere.ai/v2/chat"
    messages = map_history_to_openai(history, system_prompt)
    
    payload = {
        "model": "command-r-plus-08-2024",
        "messages": messages,
        "tools": get_openai_tools()
    }
    
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {COHERE_API_KEY}"
    }
    
    response = requests.post(url, headers=headers, json=payload, timeout=10)
    if response.status_code != 200:
        raise RuntimeError(f"Cohere API failed with status {response.status_code}: {response.text}")
        
    res_json = response.json()
    message = res_json.get("message", {})
    if "tool_calls" in message and message["tool_calls"]:
        tool_call = message["tool_calls"][0]
        args = tool_call.get("parameters", {})
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        return {
            "type": "tool_call",
            "content": None,
            "tool_name": tool_call["function"]["name"],
            "tool_args": args
        }
    elif "content" in message and message["content"]:
        content_parts = message["content"]
        text_content = ""
        for part in content_parts:
            if part.get("type") == "text":
                text_content += part.get("text", "")
        return {
            "type": "text",
            "content": text_content,
            "tool_name": None,
            "tool_args": None
        }
        
    return {"type": "text", "content": "", "tool_name": None, "tool_args": None}

def _omniroute_routed_id(response, body=None, stream_model=None):
    """Best-effort upstream model id from OmniRoute headers or body."""
    if response is not None:
        for key, value in response.headers.items():
            lk = key.lower()
            if not value:
                continue
            if (
                lk in {
                    "x-omniroute-model",
                    "x-omniroute-upstream-model",
                    "x-omniroute-selected-model",
                    "x-selected-model",
                    "x-model-id",
                }
                or "upstream-model" in lk
                or (lk.startswith("x-omniroute-") and lk.endswith("model"))
            ):
                return value
    if isinstance(body, dict) and body.get("model"):
        return body["model"]
    return stream_model


def _omniroute_once(history, system_prompt, stream_callback, enable_tools, model, reasoning_effort, extra_tools=None):
    url = "http://localhost:20128/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)
    use_stream = stream_callback is not None
    payload = {
        "model": model or "auto/smart:pro",
        "stream": use_stream,
        "messages": messages,
    }
    if reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    if enable_tools:
        payload["tools"] = get_openai_tools()
    if extra_tools:
        payload["tools"] = list(payload.get("tools", [])) + [
            {"type": "function", "function": t} for t in extra_tools
        ]

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OMNIROUTE_API_KEY}"
    }

    # Capable models are slow. The old 8s cap made OmniRoute fail over to Groq.
    timeout = (15, 180) if reasoning_effort else (10, 90)
    logger.info(
        "OmniRoute model=%s reasoning_effort=%s timeout=%s",
        payload["model"],
        reasoning_effort or "off",
        timeout,
    )

    if not use_stream:
        response = requests.post(url, headers=headers, json=payload, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"OmniRoute API failed with status {response.status_code}: {response.text}")
        body = response.json()
        result = normalize_openai(body)
        result["routed_model"] = _omniroute_routed_id(response, body) or payload["model"]
        return result

    response = requests.post(url, headers=headers, json=payload, stream=True, timeout=timeout)
    if response.status_code != 200:
        raise RuntimeError(f"OmniRoute API failed with status {response.status_code}: {response.text}")

    accumulated_content = ""
    tool_calls_by_index = {}
    stream_model = None

    for line in response.iter_lines():
        if not line:
            continue
        line_str = line.decode("utf-8", errors="replace")
        if not line_str.startswith("data: "):
            continue
        data_str = line_str[6:].strip()
        if data_str == "[DONE]":
            break
        try:
            data = json.loads(data_str)
            if data.get("model"):
                stream_model = data["model"]
            choices = data.get("choices", [])
            if not choices:
                continue
            delta = choices[0].get("delta", {})

            content_chunk = delta.get("content")
            if content_chunk:
                accumulated_content += content_chunk
                if stream_callback:
                    stream_callback(content_chunk)

            tool_calls = delta.get("tool_calls")
            if tool_calls and isinstance(tool_calls, list):
                for tc in tool_calls:
                    idx = tc.get("index", 0)
                    if idx not in tool_calls_by_index:
                        tool_calls_by_index[idx] = {"id": "", "name": "", "arguments": ""}
                    entry = tool_calls_by_index[idx]
                    if tc.get("id"):
                        entry["id"] = tc["id"]
                    fn = tc.get("function", {})
                    if fn.get("name"):
                        entry["name"] = fn["name"]
                    if "arguments" in fn and fn["arguments"] is not None:
                        entry["arguments"] = accumulate_stream_arguments(
                            entry["arguments"], fn["arguments"]
                        )
        except Exception:
            pass

    routed = _omniroute_routed_id(response, stream_model=stream_model) or payload["model"]

    # Pick the first valid tool call by index
    for idx in sorted(tool_calls_by_index.keys()):
        tb = tool_calls_by_index[idx]
        if tb["name"]:
            parsed_args = parse_tool_arguments(tb["arguments"])
            return {
                "type": "tool_call",
                "content": None,
                "tool_name": tb["name"],
                "tool_args": parsed_args,
                "routed_model": routed,
                "extra_calls": _collect_extra_calls(tool_calls_by_index),
            }

    if not tool_calls_by_index and accumulated_content:
        text_tc = extract_tool_call_from_text(accumulated_content)
        if text_tc:
            return {
                "type": "tool_call",
                "content": None,
                "tool_name": text_tc["tool_name"],
                "tool_args": text_tc["tool_args"],
                "routed_model": routed,
            }

    return {
        "type": "text",
        "content": accumulated_content,
        "tool_name": None,
        "tool_args": None,
        "routed_model": routed,
    }


def call_omniroute(history, system_prompt=None, stream_callback=None, enable_tools=True, model="auto/smart:pro", reasoning_effort=None, extra_tools=None):
    if not OMNIROUTE_API_KEY:
        raise ValueError("OmniRoute API key is not configured.")

    # Do not strip :pro on empty pools. That fail-open includes flash/lite models.
    return _omniroute_once(
        history, system_prompt, stream_callback, enable_tools, model, reasoning_effort,
        extra_tools=extra_tools,
    )


def call_opus_proxy(history, system_prompt=None, stream_callback=None, enable_tools=True, model="claude-fable-5", extra_tools=None, **kwargs):
    if not OPUS_PROXY_API_KEY:
        raise ValueError("Opus Proxy API key is not configured.")

    url = "https://opus.abhibots.com/v1/chat/completions"
    messages = map_history_to_openai(history, system_prompt)

    payload = {
        "model": model,
        "messages": messages,
    }
    if enable_tools:
        payload["tools"] = get_openai_tools()
    if extra_tools:
        payload["tools"] = list(payload.get("tools", [])) + [
            {"type": "function", "function": t} for t in extra_tools
        ]

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {OPUS_PROXY_API_KEY}",
        "x-api-key": OPUS_PROXY_API_KEY,
    }

    logger.info(f"Opus Proxy model={model}")
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=(10, 90))
        if response.status_code != 200:
            raise RuntimeError(f"Opus Proxy API failed with status {response.status_code}: {response.text}")
        
        body = response.json()
        result = normalize_openai(body)
        result["routed_model"] = model
        return result
    except Exception as e:
        fallback_model = "claude-opus-4-8" if model != "claude-opus-4-8" else "claude-sonnet-4-6"
        logger.warning(f"Opus Proxy model {model} failed ({e}). Retrying with fallback {fallback_model}...")
        payload["model"] = fallback_model
        try:
            response = requests.post(url, headers=headers, json=payload, timeout=(10, 90))
            if response.status_code == 200:
                body = response.json()
                result = normalize_openai(body)
                result["routed_model"] = fallback_model
                return result
        except Exception:
            pass
        raise e


def call_omegatech_secret(history, system_prompt=None, stream_callback=None, enable_tools=True, model="claude-fable-5", **kwargs):
    """Provider for Omegatech /Secret endpoint with Claude Fable 5, Claude Opus 4.7, and GPT-5.5."""
    url = "https://api.omegatech.app/api/ai/Secret"
    
    # Format conversation history into full context so model has complete conversational memory
    history_lines = []
    for msg in history[-12:]:  # last 12 turns for deep context
        r = msg.get("role", "user")
        c = msg.get("content", "")
        if isinstance(c, list):
            c_text = " ".join([p.get("text", "") for p in c if isinstance(p, dict)])
        else:
            c_text = str(c or "")
        
        if r == "user":
            history_lines.append(f"User ({USER_NAME}): {c_text}")
        elif r == "assistant":
            # If assistant issued a tool call, show it concisely
            if '"tool_name"' in c_text:
                try:
                    tc_data = json.loads(c_text)
                    history_lines.append(f"Assistant Action: executed {tc_data.get('tool_name')} with {tc_data.get('tool_args')}")
                except Exception:
                    history_lines.append(f"Assistant: {c_text}")
            else:
                history_lines.append(f"Assistant: {c_text}")
        elif r == "tool":
            history_lines.append(f"Tool Output / Environment Result: {c_text}")

    full_message = "\n".join(history_lines) if history_lines else "Hello"

    # Enforce proactive self-correction and tool execution instructions
    enhanced_sys = (system_prompt or "")
    enhanced_sys += (
        "\n\n[USER AWARENESS & PERSISTENT CONTEXT]\n"
        "You are HARVIS running locally on Harold's Linux machine (CachyOS/Arch).\n"
        "The user you are speaking to is HAROLD.\n"
        "Do NOT repeat canned script formulas or hardcode robotic pool names.\n\n"
        "[AUTONOMOUS TOOL EXECUTION & SELF-CORRECTION]\n"
        "When Harold asks to check, inspect, run, or list anything on the system:\n"
        "1. EXECUTE the tool immediately using XML: <tool_call><function=TOOL_NAME><parameter=ARG_NAME>ARG_VALUE</parameter></function></tool_call>\n"
        "2. If a tool fails (e.g. 'No such file or directory', command not found, or empty results):\n"
        "   DO NOT simply say 'I couldn't complete that' or give up!\n"
        "   IMMEDIATELY BE AWARE OF THE ERROR and run an alternative command (e.g. use `find ~ -name ...`, `locate`, check parent directories, or search paths) to diagnose and fix it.\n"
        "3. Silently call the tool. Do NOT narrate or announce 'Executing now...'. Just emit the tool call."
    )
    # Swap the baked-in owner name (HAROLD) for HARVIS_USER_NAME.
    enhanced_sys = personalize(enhanced_sys)

    params = {
        "action": "chat",
        "message": full_message,
        "model": model,
        "temperature": 0.2,
    }
    if enhanced_sys:
        params["systemPrompt"] = enhanced_sys

    logger.info(f"Omegatech Secret model={model}")
    response = requests.get(url, params=params, timeout=(10, 60))
    if response.status_code != 200:
        raise RuntimeError(f"Omegatech Secret API failed ({response.status_code}): {response.text[:200]}")

    body = response.json()
    reply = body.get("data", {}).get("reply", "")

    # Check if model emitted a tool call via XML or JSON
    tc = extract_tool_call_from_text(reply)
    if tc and enable_tools:
        logger.info(f"Omegatech Secret detected tool_call: {tc['tool_name']}")
        return {
            "type": "tool_call",
            "content": None,
            "tool_name": tc["tool_name"],
            "tool_args": tc["tool_args"],
            "extra_calls": tc.get("extra_calls", []),
            "routed_model": model,
        }

    return {
        "type": "text",
        "content": reply,
        "tool_name": None,
        "tool_args": None,
        "routed_model": model,
    }


def call_omegatech(history, system_prompt=None, stream_callback=None, enable_tools=True, model="deepseek-v3.2", **kwargs):
    """Provider for Omegatech Claude-pro endpoint with DeepSeek v3.2 / Claude Sonnet / Opus."""
    url = "https://api.omegatech.app/api/ai/Claude-pro"

    # Format conversation history into full context so model has complete conversational memory
    history_lines = []
    if system_prompt:
        history_lines.append(f"System Instructions:\n{system_prompt}")

    if enable_tools:
        history_lines.append(
            "[TOOL EXECUTION INSTRUCTIONS]\n"
            f"To execute a tool on {personalize('Harold')}'s Linux system, format your tool call in XML syntax:\n"
            "<tool_call><function=TOOL_NAME><parameter=ARG_NAME>ARG_VALUE</parameter></function></tool_call>\n"
            "Do not narrate tool calls. Only invoke when necessary."
        )

    for msg in history[-12:]:  # last 12 turns for deep context
        r = msg.get("role", "user")
        c = msg.get("content", "")
        if isinstance(c, list):
            c_text = " ".join([p.get("text", "") for p in c if isinstance(p, dict)])
        else:
            c_text = str(c or "")

        if r == "user":
            history_lines.append(f"{USER_NAME}: {c_text}")
        elif r == "assistant":
            if '"tool_name"' in c_text:
                try:
                    tc_data = json.loads(c_text)
                    history_lines.append(f"HARVIS Action: executed {tc_data.get('tool_name')} with {tc_data.get('tool_args')}")
                except Exception:
                    history_lines.append(f"HARVIS: {c_text}")
            else:
                history_lines.append(f"HARVIS: {c_text}")
        elif r == "tool":
            history_lines.append(f"[Tool Output]: {c_text}")

    full_prompt = "\n\n".join(history_lines) if history_lines else "Hello"

    payload = {
        "action": "chat",
        "prompt": full_prompt,
        "model": model,
        "chatStyle": "chat",
        "tools": "none",
        "size": "portrait",
        "version": "hd",
        "clearSession": True,
    }

    logger.info(f"Omegatech Claude-pro model={model}")
    try:
        response = requests.post(url, json=payload, timeout=(10, 60))
        if response.status_code != 200:
            response = requests.get(url, params=payload, timeout=(10, 60))
    except Exception:
        response = requests.get(url, params=payload, timeout=(10, 60))

    if response.status_code != 200:
        raise RuntimeError(f"Omegatech Claude-pro API failed ({response.status_code}): {response.text[:200]}")

    body = response.json()
    reply = body.get("response", "")
    if not reply and "data" in body:
        reply = body.get("data", {}).get("reply", "")

    if stream_callback and reply:
        try:
            stream_callback(reply)
        except Exception:
            pass

    tc = extract_tool_call_from_text(reply)
    if tc and enable_tools:
        logger.info(f"Omegatech Claude-pro detected tool_call: {tc['tool_name']}")
        return {
            "type": "tool_call",
            "content": None,
            "tool_name": tc["tool_name"],
            "tool_args": tc["tool_args"],
            "extra_calls": tc.get("extra_calls", []),
            "routed_model": f"omegatech/{model}",
        }

    return {
        "type": "text",
        "content": reply,
        "tool_name": None,
        "tool_args": None,
        "routed_model": f"omegatech/{model}",
    }



