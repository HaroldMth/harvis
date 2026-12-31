#!/usr/bin/env bash
set -euo pipefail

# One-command portable installer for HARVIS (Linux x64)
# Handles:
#   - Auto-detecting repo path (works whether cloned as ~/HARVIS, ~/Harvis, or anywhere else)
#   - Python venv + requirements + SQLite init_db()
#   - Prebuilt harvis-tui binary + portable $HOME wrapper (no bun/Node/Flutter required)
#   - ~/.harvis/opencode.json with exact MCP path + optional Token Harbor Free (only free models)
#   - Optional interactive .env setup (HARVIS_USER_NAME, Telegram, Token Harbor)
#   - Dedicated Kitty desktop window + icon + .desktop launcher
#   - All 5 systemd --user services (bridge, telegram, companion, zero-dep Python LAN relay, window)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RELEASE_TAG="${HARVIS_RELEASE_TAG:-v1.0.3}"
RELEASE_BASE="https://github.com/HaroldMth/harvis/releases/download/$RELEASE_TAG"

INSTALL_BIN="$HOME/.harvis/bin"
LOCAL_BIN="$HOME/.local/bin"
TUI_DIR="$HOME/.harvis/tui"
CONFIG_FILE="$HOME/.harvis/opencode.json"
SYSTEMD_DIR="$HOME/.config/systemd/user"
APPS_DIR="$HOME/.local/share/applications"

log() { printf '\033[1;34m[harvis-install]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[harvis-install]\033[0m %s\n' "$*"; }

log "Repo root: $REPO_ROOT"
mkdir -p "$INSTALL_BIN" "$LOCAL_BIN" "$TUI_DIR" "$SYSTEMD_DIR" "$APPS_DIR"

# 1. Python venv + dependencies + DB init
if [ ! -x "$REPO_ROOT/.venv/bin/python" ]; then
  log "Creating Python virtual environment..."
  python3 -m venv "$REPO_ROOT/.venv"
fi
log "Installing Python dependencies..."
"$REPO_ROOT/.venv/bin/pip" install -q -r "$REPO_ROOT/requirements.txt"
log "Initializing SQLite database..."
(cd "$REPO_ROOT" && "$REPO_ROOT/.venv/bin/python" -c "from db.store import init_db; init_db(); print('DB OK')")

# 2. Prebuilt harvis-tui binary + icon
if [ ! -x "$INSTALL_BIN/harvis-tui" ]; then
  log "Downloading prebuilt harvis-tui from release $RELEASE_TAG..."
  TMP_DIR="$(mktemp -d)"
  trap 'rm -rf "$TMP_DIR"' EXIT
  curl -fL "$RELEASE_BASE/harvis-tui-linux-x64.tar.gz" -o "$TMP_DIR/harvis-tui.tar.gz"
  tar -xzf "$TMP_DIR/harvis-tui.tar.gz" -C "$TMP_DIR"
  cp "$TMP_DIR/harvis-tui-linux-x64/harvis-tui" "$INSTALL_BIN/harvis-tui"
  chmod +x "$INSTALL_BIN/harvis-tui"
fi

if [ ! -f "$HOME/.harvis/harvis-icon.png" ]; then
  curl -fsSL "$RELEASE_BASE/harvis-icon.png" -o "$HOME/.harvis/harvis-icon.png" || warn "Could not download harvis-icon.png (optional)"
fi

# 3. Portable launcher (~/.local/bin/harvis) — syncs .env on every launch & never hardcodes /home/harold
cat > "$LOCAL_BIN/harvis" <<EOF
#!/usr/bin/env bash
export OPENCODE_CONFIG="\${OPENCODE_CONFIG:-\$HOME/.harvis/opencode.json}"
export OPENCODE_CONFIG_DIR="\${OPENCODE_CONFIG_DIR:-\$HOME/.harvis/tui}"
export HARVIS_BRIDGE_URL="\${HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}"
export HARVIS_WORKSPACE_URL="\${HARVIS_WORKSPACE_URL:-http://127.0.0.1:18793}"
export HARVIS_REPO="\${HARVIS_REPO:-$REPO_ROOT}"
if [ -x "\$HARVIS_REPO/.venv/bin/python" ] && [ -f "\$HARVIS_REPO/scripts/sync-env.py" ]; then
  "\$HARVIS_REPO/.venv/bin/python" "\$HARVIS_REPO/scripts/sync-env.py" >/dev/null 2>&1 || true
fi
if [ -z "\${TOKENHARBOR_API_KEY:-}" ] && [ -f "\$HOME/.tokens" ]; then
  _th_key="\$(grep -m1 '^TOKENHARBOR_API_KEY=' "\$HOME/.tokens" 2>/dev/null | cut -d= -f2-)"
  [ -n "\$_th_key" ] && export TOKENHARBOR_API_KEY="\$_th_key"
  unset _th_key
fi
exec "\$HOME/.harvis/bin/harvis-tui" "\$@"
EOF
chmod +x "$LOCAL_BIN/harvis"

# Pin HARVIS TUI managed server to 18791 so it never clashes with stock OpenCode (49374)
if [ ! -f "$TUI_DIR/service.json" ]; then
  echo '{ "port": 18791 }' > "$TUI_DIR/service.json"
  chmod 600 "$TUI_DIR/service.json"
fi

# 4. Seed full .env from .env.example (only copy when missing so existing values are kept)
ENV_FILE="$REPO_ROOT/.env"
if [ ! -f "$ENV_FILE" ]; then
  if [ -f "$REPO_ROOT/.env.example" ]; then
    cp "$REPO_ROOT/.env.example" "$ENV_FILE"
  else
    touch "$ENV_FILE"
  fi
fi
chmod 600 "$ENV_FILE"

set_env_if_missing() {
  local key="$1"
  local val="$2"
  [ -n "$val" ] || return 0
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${val}|" "$ENV_FILE"
  else
    echo "${key}=${val}" >> "$ENV_FILE"
  fi
}

get_env_val() {
  grep -m1 "^$1=" "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true
}

if [ -t 0 ]; then
  if [ -z "$(get_env_val HARVIS_USER_NAME)" ]; then
    read -rp "What should HARVIS call you? [User]: " IN_NAME
    set_env_if_missing "HARVIS_USER_NAME" "${IN_NAME:-User}"
  fi
  if [ -z "$(get_env_val TELEGRAM_BOT_TOKEN)" ]; then
    read -rp "Telegram Bot Token (Enter to skip): " IN_TG_TOKEN
    set_env_if_missing "TELEGRAM_BOT_TOKEN" "$IN_TG_TOKEN"
  fi
  if [ -n "$(get_env_val TELEGRAM_BOT_TOKEN)" ] && [ -z "$(get_env_val TELEGRAM_ALLOWED_USERS)" ]; then
    read -rp "Allowed Telegram User ID(s), comma-separated: " IN_TG_USERS
    set_env_if_missing "TELEGRAM_ALLOWED_USERS" "$IN_TG_USERS"
  fi
  if [ -z "$(get_env_val TOKENHARBOR_API_KEY)" ]; then
    read -rsp "Token Harbor API key (optional, for DeepSeek V4.1 Flash Free on Telegram — Enter to skip): " IN_TH_KEY
    echo
    if [ -n "$IN_TH_KEY" ]; then
      set_env_if_missing "TOKENHARBOR_API_KEY" "$IN_TH_KEY"
      set_env_if_missing "TOKENHARBOR_MODEL" "deepseek-v4.1-flash:free"
    fi
  fi
  if [ -z "$(get_env_val OPENROUTER)" ]; then
    read -rsp "OpenRouter API key (optional, for Particle-1 Free on Telegram — Enter to skip): " IN_OR_KEY
    echo
    if [ -n "$IN_OR_KEY" ]; then
      set_env_if_missing "OPENROUTER" "$IN_OR_KEY"
      set_env_if_missing "OPENROUTER_MODEL" "particle-ai/particle-1:free"
    fi
  fi
fi

TH_KEY="$(get_env_val TOKENHARBOR_API_KEY)"

# 5. Write ~/.harvis/tui/persona.md (personalized with HARVIS_USER_NAME) & ~/.harvis/opencode.json
USER_NAME_VAL="$(get_env_val HARVIS_USER_NAME)"
USER_NAME_VAL="${USER_NAME_VAL:-User}"
(cd "$REPO_ROOT" && "$REPO_ROOT/.venv/bin/python" - "$TUI_DIR/persona.md" "$USER_NAME_VAL" <<'PY'
import sys
from pathlib import Path
import config
from brain.prompts import TUI_PERSONA

out = Path(sys.argv[1])
name = sys.argv[2].strip() or "User"
text = TUI_PERSONA
for old in (config.USER_NAME, "Harold"):
    if old and old != name:
        text = text.replace(old, name).replace(old.upper(), name.upper())
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(text.strip() + "\n", encoding="utf-8")
print(f"Wrote {out} (user: {name})")
PY
)

python3 - "$REPO_ROOT" "$CONFIG_FILE" "$TH_KEY" "$TUI_DIR/persona.md" <<'PY'
import json
import os
import sys
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
cfg_path = Path(sys.argv[2])
th_key = sys.argv[3].strip()
persona_path = str(Path(sys.argv[4]).resolve())

if cfg_path.exists():
    try:
        cfg = json.loads(cfg_path.read_text())
    except Exception:
        cfg = {}
else:
    cfg = {}

cfg.setdefault("$schema", "https://opencode.ai/config.json")
cfg.setdefault("model", "opencode/deepseek-v4.1-flash-free")
cfg.setdefault("theme", "harvis")
instructions = cfg.setdefault("instructions", [])
if persona_path not in instructions:
    instructions.append(persona_path)

providers = cfg.setdefault("provider", {})
providers["harvis"] = {
    "npm": "@ai-sdk/openai-compatible",
    "name": "HARVIS Router",
    "options": {
        "baseURL": "http://127.0.0.1:18790/v1",
        "apiKey": "harvis-local",
    },
    "models": {
        "deepseek-v4.1-flash-1017": {
            "name": "DeepSeek V4.1 Flash (HARVIS DL Pool)",
            "limit": {"context": 1000000, "output": 65536},
            "tool_call": True,
        },
        "harvis-auto": {
            "name": "HARVIS Auto Router",
            "limit": {"context": 128000, "output": 8192},
            "tool_call": True,
        },
    },
}

# Use custom provider ID "tokenharbor-free" so OpenCode does NOT merge paid catalog models
providers.pop("tokenharbor", None)
if th_key:
    providers["tokenharbor-free"] = {
        "npm": "@ai-sdk/openai-compatible",
        "name": "Token Harbor Free",
        "options": {
            "baseURL": "https://tokenharbor.ai/v1",
            "apiKey": th_key,
        },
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

cfg.setdefault("mcp", {})["harvis-tools"] = {
    "type": "local",
    "command": [str(repo / ".venv/bin/python"), "-m", "brain.mcp_server"],
    "cwd": str(repo),
    "environment": {"PYTHONPATH": str(repo)},
    "enabled": True,
    "timeout": 120000,
}

cfg_path.write_text(json.dumps(cfg, indent=2) + "\n")
os.chmod(cfg_path, 0o600)
print(f"Wrote {cfg_path} (MCP cwd: {repo})")
PY

# 6. Dedicated Kitty desktop app (opt-in, polite prompt)
INSTALL_DESKTOP_APP="n"
ENABLE_AUTO_RESPAWN="n"
KITTY_BIN="$(command -v kitty 2>/dev/null || true)"
if [ -z "$KITTY_BIN" ] && [ -x "$HOME/.local/kitty.app/bin/kitty" ]; then
  KITTY_BIN="$HOME/.local/kitty.app/bin/kitty"
fi

if [ -t 0 ]; then
  echo ""
  log "Desktop App Setup"
  echo "  Would you like to install the HARVIS desktop app on your system?"
  echo "  It runs in a dedicated Kitty terminal window with the HARVIS theme, tabs, and app icon."
  echo "  If you choose not to install it (or don't want Kitty), no problem — you can still"
  echo "  run HARVIS anytime by typing 'harvis' in your own terminal."
  read -rp "  Install the HARVIS desktop app? [y/N]: " ANS_DESKTOP
  case "${ANS_DESKTOP:-n}" in
    y|Y|yes|YES) INSTALL_DESKTOP_APP="y" ;;
    *) INSTALL_DESKTOP_APP="n" ;;
  esac

  if [ "$INSTALL_DESKTOP_APP" = "y" ] && [ -z "$KITTY_BIN" ]; then
    echo ""
    log "Kitty is not installed yet."
    read -rp "  Install Kitty via its official standalone installer (no sudo, works on any distro)? [y/N]: " ANS_KITTY
    case "${ANS_KITTY:-n}" in
      y|Y|yes|YES)
        curl -fL https://sw.kovidgoyal.net/kitty/installer.sh | sh /dev/stdin launch=n
        KITTY_BIN="$HOME/.local/kitty.app/bin/kitty"
        ;;
      *)
        warn "Skipping Kitty install. You can still run HARVIS anytime with:  harvis"
        INSTALL_DESKTOP_APP="n"
        ;;
    esac
  fi

  if [ "$INSTALL_DESKTOP_APP" = "y" ] && [ -n "$KITTY_BIN" ]; then
    read -rp "  Auto-reopen the HARVIS window on login and when closed? [y/N]: " ANS_RESPAWN
    case "${ANS_RESPAWN:-n}" in
      y|Y|yes|YES) ENABLE_AUTO_RESPAWN="y" ;;
      *) ENABLE_AUTO_RESPAWN="n" ;;
    esac
  fi
fi

if [ "$INSTALL_DESKTOP_APP" = "y" ] && [ -n "$KITTY_BIN" ]; then
  cat > "$INSTALL_BIN/harvis-tab.sh" <<'EOF'
#!/usr/bin/env bash
export PATH="$HOME/.local/bin:$PATH"
export OPENCODE_CONFIG="${OPENCODE_CONFIG:-$HOME/.harvis/opencode.json}"
export OPENCODE_CONFIG_DIR="${OPENCODE_CONFIG_DIR:-$HOME/.harvis/tui}"
export HARVIS_BRIDGE_URL="${HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}"
export HARVIS_WORKSPACE_URL="${HARVIS_WORKSPACE_URL:-http://127.0.0.1:18793}"
if command -v fish >/dev/null 2>&1; then
  exec "$(command -v fish)" -i -c 'while true; harvis; sleep 1; end'
fi
exec bash -c 'while true; harvis; sleep 1; done'
EOF
  chmod +x "$INSTALL_BIN/harvis-tab.sh"

  cat > "$HOME/.harvis/kitty.conf" <<EOF
term xterm-256color
font_size 11.0
tab_bar_min_tabs 1
tab_bar_edge top
tab_bar_style powerline
tab_powerline_style slanted
tab_title_template "{index}: {title}"
background #0f1117
foreground #e6edf3
cursor #58a6ff
active_tab_foreground   #0f1117
active_tab_background   #58a6ff
active_tab_font_style   bold
inactive_tab_foreground #8b949e
inactive_tab_background #161b22
window_padding_width 6
remember_window_size no
initial_window_width 92c
initial_window_height 24c
confirm_os_window_close 0
enable_audio_bell no
map ctrl+shift+t launch --type=tab --tab-title=HARVIS $INSTALL_BIN/harvis-tab.sh
EOF

  cat > "$HOME/.harvis/kitty-session.conf" <<EOF
new_tab HARVIS
cd ~
launch $INSTALL_BIN/harvis-tab.sh
EOF

  cat > "$INSTALL_BIN/launch-harvis-window.sh" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
exec "$KITTY_BIN" \
  --class harvis-tui \
  --title HARVIS \
  --config "\$HOME/.harvis/kitty.conf" \
  --session "\$HOME/.harvis/kitty-session.conf"
EOF
  chmod +x "$INSTALL_BIN/launch-harvis-window.sh"

  cat > "$APPS_DIR/harvis-tui.desktop" <<EOF
[Desktop Entry]
Name=HARVIS
GenericName=HARVIS Terminal Assistant
Comment=Dedicated HARVIS Terminal Window
Exec=$INSTALL_BIN/launch-harvis-window.sh
Icon=$HOME/.harvis/harvis-icon.png
Terminal=false
Type=Application
Categories=System;TerminalEmulator;
StartupWMClass=harvis-tui
EOF
  update-desktop-database "$APPS_DIR" 2>/dev/null || true
else
  log "Skipping desktop app & Kitty setup. Launch HARVIS anytime with:  harvis"
fi

# 7. systemd --user services (zero-dep Python LAN relay instead of socat)
cat > "$SYSTEMD_DIR/harvis-bridge.service" <<EOF
[Unit]
Description=HARVIS Bridge Daemon
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$REPO_ROOT
ExecStart=$REPO_ROOT/.venv/bin/python main.py --serve
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

cat > "$SYSTEMD_DIR/harvis-telegram.service" <<EOF
[Unit]
Description=HARVIS Telegram Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=$REPO_ROOT
ExecStart=$REPO_ROOT/.venv/bin/python -m telegram_bot.bot
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=default.target
EOF

cat > "$SYSTEMD_DIR/harvis-companion.service" <<EOF
[Unit]
Description=HARVIS Mobile Desktop Companion
After=network.target graphical-session.target

[Service]
Type=simple
WorkingDirectory=$REPO_ROOT
Environment="DISPLAY=${DISPLAY:-:0}"
Environment="WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-wayland-0}"
Environment="XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
ExecStart=$REPO_ROOT/.venv/bin/python -m brain.mobile_companion --host 0.0.0.0 --port 18792
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

cat > "$SYSTEMD_DIR/harvis-lan-relay.service" <<EOF
[Unit]
Description=HARVIS LAN Relay (0.0.0.0:18801 -> 127.0.0.1:18791)
After=network.target

[Service]
Type=simple
ExecStart=$REPO_ROOT/.venv/bin/python $REPO_ROOT/scripts/lan-relay.py
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

cat > "$SYSTEMD_DIR/harvis-window.service" <<EOF
[Unit]
Description=HARVIS Dedicated Terminal Window (Kitty + HARVIS TUI)
After=graphical-session.target harvis-bridge.service
Wants=harvis-bridge.service
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$HOME
ExecStart=$INSTALL_BIN/launch-harvis-window.sh
Restart=always
RestartSec=2

[Install]
WantedBy=default.target
EOF

# 7. Always-on 24/7 background services (opt-in, polite prompt)
ENABLE_BACKGROUND_SERVICES="n"
if [ -t 0 ]; then
  echo ""
  log "Always-On Background Services"
  echo "  Would you like HARVIS to run 24/7 in the background (auto-start on boot and"
  echo "  restart automatically if closed or crashed)?"
  echo "    • Includes: Bridge daemon, Mobile Companion, LAN Relay (and Telegram bot if configured)"
  echo "    • If you say 'n', nothing runs in the background — you can enable them later with:"
  echo "      systemctl --user enable --now harvis-bridge harvis-companion harvis-lan-relay harvis-telegram"
  read -rp "  Enable 24/7 background services? [y/N]: " ANS_BG
  case "${ANS_BG:-n}" in
    y|Y|yes|YES) ENABLE_BACKGROUND_SERVICES="y" ;;
    *) ENABLE_BACKGROUND_SERVICES="n" ;;
  esac
fi

systemctl --user disable --now harvis-lan-relay.socket 2>/dev/null || true
systemctl --user daemon-reload
if [ "$ENABLE_BACKGROUND_SERVICES" = "y" ]; then
  systemctl --user enable --now harvis-bridge.service harvis-companion.service harvis-lan-relay.service
  [ -n "$(get_env_val TELEGRAM_BOT_TOKEN)" ] && systemctl --user enable --now harvis-telegram.service
  loginctl enable-linger "$USER" 2>/dev/null || true
else
  log "Skipping auto-start of 24/7 background services (unit files were still created)."
fi
if [ "$ENABLE_AUTO_RESPAWN" = "y" ] && [ -x "$INSTALL_BIN/launch-harvis-window.sh" ]; then
  systemctl --user enable --now harvis-window.service
fi

echo ""
log "Install complete!"
echo "  - Run TUI:            harvis   (add ~/.local/bin to PATH if needed)"
echo "  - Pair mobile:        $REPO_ROOT/.venv/bin/python -m brain.mobile_companion --pair-code"
echo "  - Check services:     systemctl --user status harvis-bridge harvis-telegram harvis-companion harvis-lan-relay harvis-window --no-pager"
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -qi "active"; then
  warn "UFW is active — allow mobile ports with:  sudo ufw allow 18801/tcp && sudo ufw allow 18792/tcp"
fi
