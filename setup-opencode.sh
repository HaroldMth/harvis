#!/usr/bin/env bash
# Add HARVIS to your own OpenCode install.
#
#   bash setup-opencode.sh
#
# What it does:
#   1. Install OpenCode if `opencode` is not on PATH.
#   2. Add the HARVIS model router and the HARVIS tools (MCP) to your
#      OpenCode config, so OpenCode can call HARVIS tools (screen, desktop,
#      Telegram) and use the HARVIS provider chain.
#   3. Keep every other OpenCode setting you already have.
#
# HARVIS must be running for the router and the tools to answer:
#   .venv/bin/python main.py --serve      # bridge on 127.0.0.1:18790
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BRIDGE_URL="${HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}"
PYTHON="$REPO_ROOT/.venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="$(command -v python3)"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/opencode"
CONFIG_FILE="$CONFIG_DIR/opencode.json"

say() { printf '\n== %s\n' "$*"; }

# ── 1. OpenCode ──────────────────────────────────────────────────────────────
say "1/3 Check OpenCode"
if ! command -v opencode >/dev/null 2>&1 && [ ! -x "$HOME/.opencode/bin/opencode" ]; then
  echo "OpenCode is not installed. Installing it now..."
  curl -fsSL https://opencode.ai/install | bash || {
    echo "The install failed. Install OpenCode by hand: https://opencode.ai/docs/"
    exit 1
  }
fi
export PATH="$HOME/.opencode/bin:$PATH"
if command -v opencode >/dev/null 2>&1; then
  echo "OpenCode: $(opencode --version 2>&1 | head -n 1)"
else
  echo "WARN: opencode is still not on PATH. Add ~/.opencode/bin to PATH."
fi

# ── 2. Config ────────────────────────────────────────────────────────────────
say "2/3 Write HARVIS into $CONFIG_FILE"
mkdir -p "$CONFIG_DIR"
HARVIS_REPO="$REPO_ROOT" HARVIS_PY="$PYTHON" HARVIS_BRIDGE="$BRIDGE_URL" \
CONFIG_FILE="$CONFIG_FILE" "$PYTHON" - <<'PY'
import json
import os
from pathlib import Path

path = Path(os.environ["CONFIG_FILE"])
repo = os.environ["HARVIS_REPO"]
python = os.environ["HARVIS_PY"]
base_url = os.environ["HARVIS_BRIDGE"]

cfg = {}
if path.exists():
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except Exception:
        backup = path.with_suffix(".json.bak")
        path.replace(backup)
        print("Could not read the old config. Saved it as %s" % backup)
        cfg = {}

cfg.setdefault("$schema", "https://opencode.ai/config.json")

# Models that the HARVIS bridge offers (same list as brain/bridge.py
# MODEL_CATALOG: default, auto router, and the Groq model).
models = {
    "deepseek-v4.1-flash-1017": {
        "name": "HARVIS DeepSeek V4.1 Flash (DL pool)",
        "limit": {"context": 1000000, "output": 65536},
        "tool_call": True,
    },
    "harvis-auto": {
        "name": "HARVIS Auto Router (DL -> Groq -> Gemini)",
        "limit": {"context": 128000, "output": 8192},
        "tool_call": True,
    },
    "gpt-oss-120b": {
        "name": "GPT-OSS 120B (Groq)",
        "limit": {"context": 128000, "output": 8192},
        "tool_call": True,
    },
}

provider = dict(cfg.get("provider") or {})
provider["harvis"] = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "HARVIS Router",
    "options": {"baseURL": base_url, "apiKey": "harvis-local"},
    "models": models,
}
cfg["provider"] = provider

mcp = dict(cfg.get("mcp") or {})
mcp["harvis-tools"] = {
    "type": "local",
    "command": [python, "-m", "brain.mcp_server"],
    "cwd": repo,
    "environment": {"PYTHONPATH": repo},
    "enabled": True,
    "timeout": 120000,
}
cfg["mcp"] = mcp

path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
print("Wrote %s" % path)
PY

# ── 3. Check ─────────────────────────────────────────────────────────────────
say "3/3 Check the HARVIS bridge"
if curl -fsS --max-time 3 "${BRIDGE_URL%/v1}/health" >/dev/null 2>&1; then
  echo "HARVIS bridge answers on $BRIDGE_URL"
else
  echo "HARVIS bridge is not running. Start it with:"
  echo "  .venv/bin/python main.py --serve"
fi

cat <<'EOF'

== Done
In OpenCode:
  /models            pick "HARVIS Router" or your own free model
  the harvis-tools MCP server gives you: screen capture and analysis,
  desktop aim/look/click, key press, typing, clipboard, media, volume,
  Telegram send, weather, system info, plans.

Free models in OpenCode: run `opencode auth login` and pick a provider that
offers a free tier. Its free models work without any HARVIS key.
EOF
