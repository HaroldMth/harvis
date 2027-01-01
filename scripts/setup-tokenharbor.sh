#!/usr/bin/env bash
set -euo pipefail

# Sets up Token Harbor (free DeepSeek V4.1 Flash / MiMo V2.6 Flash) for:
#   - TUI & Mobile (~/.harvis/opencode.json)
#   - Telegram & Bridge (config.py, brain/providers.py, brain/router.py, .env)
# Also fixes old hardcoded home paths in ~/.local/bin/harvis and ~/Harvis vs ~/HARVIS mismatch.

REPO=""
for d in "$HOME/Harvis" "$HOME/HARVIS"; do
  if [ -d "$d/brain" ]; then
    REPO="$d"
    break
  fi
done
[ -n "$REPO" ] || { echo "HARVIS repo not found at ~/Harvis or ~/HARVIS"; exit 1; }
echo "Using repo: $REPO"

read -rsp "Paste your Token Harbor API key (thk_live_...): " TH_KEY
echo
[ -n "$TH_KEY" ] || { echo "No key entered."; exit 1; }

# 1. Fix launcher path if it still points to an old home directory
if [ -f "$HOME/.local/bin/harvis" ]; then
  sed -i -e 's|/home/[^/]*/HARVIS|$HOME/HARVIS|g' -e 's|/home/[^/]*/Harvis|$HOME/Harvis|g' "$HOME/.local/bin/harvis"
fi

# 2. Save key in .env (for Telegram & bridge)
ENV_FILE="$REPO/.env"
touch "$ENV_FILE"
sed -i '/^TOKENHARBOR_API_KEY=/d;/^TOKENHARBOR_MODEL=/d' "$ENV_FILE"
{
  echo "TOKENHARBOR_API_KEY=$TH_KEY"
  echo "TOKENHARBOR_MODEL=deepseek-v4.1-flash:free"
} >> "$ENV_FILE"
chmod 600 "$ENV_FILE"

# 3. Patch config.py, brain/providers.py, brain/router.py (idempotent) + update opencode.json
python3 - "$REPO" "$TH_KEY" <<'PY'
import json
import os
import sys
from pathlib import Path

repo = Path(sys.argv[1])
th_key = sys.argv[2]

# config.py
cfg_py = repo / "config.py"
txt = cfg_py.read_text()
if "TOKENHARBOR_API_KEY" not in txt:
    anchor = 'OPUS_PROXY_API_KEY    = os.getenv("OPUS_PROXY")'
    addition = (
        '\nTOKENHARBOR_API_KEY   = os.getenv("TOKENHARBOR_API_KEY") or os.getenv("TOKENHARBOR")'
        '\nTOKENHARBOR_MODEL     = os.getenv("TOKENHARBOR_MODEL", "deepseek-v4.1-flash:free")'
    )
    if anchor in txt:
        txt = txt.replace(anchor, anchor + addition, 1)
    else:
        txt += addition + "\n"
    cfg_py.write_text(txt)
    print("Patched", cfg_py)

# brain/providers.py
prov_py = repo / "brain/providers.py"
txt = prov_py.read_text()
if "def call_tokenharbor" not in txt:
    imp_anchor = "    OPUS_PROXY_API_KEY,"
    if imp_anchor in txt:
        txt = txt.replace(imp_anchor, imp_anchor + "\n    TOKENHARBOR_API_KEY,\n    TOKENHARBOR_MODEL,", 1)
    fn_code = '''def call_tokenharbor(history, system_prompt=None, stream_callback=None, enable_tools=True, model=None, extra_tools=None, **kwargs):
    """Token Harbor OpenAI-compatible endpoint (e.g. deepseek-v4.1-flash:free, mimo-v2.6-flash:free)."""
    if not TOKENHARBOR_API_KEY:
        raise ValueError("Token Harbor API key is not configured.")
    url = "https://tokenharbor.ai/v1/chat/completions"
    chosen_model = model or TOKENHARBOR_MODEL or "deepseek-v4.1-flash:free"
    messages = map_history_to_openai(history, system_prompt)
    tools = get_openai_tools()
    if extra_tools:
        tools = tools + [{"type": "function", "function": t} for t in extra_tools]
    payload = {"model": chosen_model, "messages": messages}
    if enable_tools and tools:
        payload["tools"] = tools
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {TOKENHARBOR_API_KEY}"}
    res = call_openai_compatible(url, headers, payload, stream_callback=stream_callback, timeout=60)
    res["routed_model"] = chosen_model
    return res


'''
    fn_anchor = "def call_openrouter("
    assert fn_anchor in txt, "call_openrouter anchor not found in brain/providers.py"
    txt = txt.replace(fn_anchor, fn_code + fn_anchor, 1)
    prov_py.write_text(txt)
    print("Patched", prov_py)

# brain/router.py
rtr_py = repo / "brain/router.py"
txt = rtr_py.read_text()
if "call_tokenharbor" not in txt:
    imp_anchor = "    call_dl_deepseek,"
    assert imp_anchor in txt, "call_dl_deepseek import anchor not found in brain/router.py"
    txt = txt.replace(imp_anchor, imp_anchor + "\n    call_tokenharbor,", 1)
    chain_anchor = '    {"name": "dl_deepseek",        "func": call_dl_deepseek},'
    assert chain_anchor in txt, "dl_deepseek chain anchor not found in brain/router.py"
    txt = txt.replace(
        chain_anchor,
        chain_anchor + '\n    {"name": "tokenharbor",        "func": call_tokenharbor},',
        1,
    )
    rtr_py.write_text(txt)
    print("Patched", rtr_py)

# ~/.harvis/opencode.json (TUI + Mobile + fix repo path)
oc_path = Path(os.path.expanduser("~/.harvis/opencode.json"))
if oc_path.exists():
    oc = json.loads(oc_path.read_text())
else:
    oc_path.parent.mkdir(parents=True, exist_ok=True)
    oc = {"$schema": "https://opencode.ai/config.json"}

oc.setdefault("provider", {})["tokenharbor"] = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "Token Harbor",
    "options": {"baseURL": "https://tokenharbor.ai/v1", "apiKey": th_key},
    "models": {
        "deepseek-v4.1-flash:free": {
            "name": "DeepSeek V4.1 Flash (Free)",
            "limit": {"context": 1048576, "output": 131072},
            "tool_call": True,
        },
        "mimo-v2.6-flash:free": {
            "name": "MiMo V2.6 Flash (Free)",
            "limit": {"context": 1048576, "output": 131072},
            "tool_call": True,
        },
    },
}
oc.setdefault("mcp", {})["harvis-tools"] = {
    "type": "local",
    "command": [str(repo / ".venv/bin/python"), "-m", "brain.mcp_server"],
    "cwd": str(repo),
    "environment": {"PYTHONPATH": str(repo)},
    "enabled": True,
    "timeout": 120000,
}
oc_path.write_text(json.dumps(oc, indent=2))
print("Updated", oc_path)
PY

# 4. Quick key test
echo "Testing Token Harbor key..."
RESP=$(curl -sS https://tokenharbor.ai/v1/chat/completions \
  -H "Authorization: Bearer $TH_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model":"deepseek-v4.1-flash:free","messages":[{"role":"user","content":"Reply with OK"}]}')
if echo "$RESP" | grep -q '"choices"'; then
  echo "SUCCESS! Token Harbor is wired for TUI, Mobile, and Telegram."
else
  echo "API test failed: $RESP"
  exit 1
fi
echo "Restart harvis and your Telegram bot to pick up the new provider."
