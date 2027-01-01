#!/usr/bin/env bash
# HARVIS installer for a fresh machine. Run it from the folder you unpacked.
# Needs internet. Run as a normal user, but see the browser step: it may need sudo.
set -euo pipefail
cd "$(dirname "$0")"
say() { printf '\n== %s\n' "$*"; }

command -v python3 >/dev/null || { echo "Install python3 first (3.12 or newer)."; exit 1; }

if [ ! -d .venv ]; then
  say "1/5 Create the Python env"
  python3 -m venv .venv --system-site-packages
fi
. .venv/bin/activate

say "2/5 Install Python packages"
pip install --upgrade pip >/dev/null
pip install -r requirements.txt

# Chromium needs shared libraries from the distro. --with-deps installs both,
# but it needs root. If that fails, still get the browser and print the command.
say "3/5 Download the browser that Playwright uses, and its system libraries"
playwright install chromium || echo "WARN: the browser download failed. Check your internet."
if ! playwright install-deps chromium >/dev/null 2>&1; then
  if command -v pacman >/dev/null 2>&1; then
    SUDO=""; [ "$(id -u)" -ne 0 ] && SUDO="sudo"
    echo "Installing the Arch libraries the browser needs (uses sudo)..."
    $SUDO pacman -S --noconfirm --needed nss nspr atk at-spi2-core libcups libdrm \
      libxkbcommon libxcomposite libxdamage libxfixes libxrandr mesa pango cairo \
      alsa-lib gtk3 libx11 libxcb libxext libxi \
      || echo "WARN: could not install the browser libraries. See README.md."
  else
    echo "WARN: install the browser libraries by hand:"
    echo "      sudo .venv/bin/playwright install-deps chromium"
  fi
fi

if [ ! -f .env ]; then
  cp .env.example .env
  say "4/5 Made .env. Open it and add your own key: GROQ or GEMINI."
else
  say "4/5 .env already exists, kept it."
fi

# Ask for the name HARVIS calls the owner. Prompts use it instead of HAROLD.
if grep -qE '^HARVIS_USER_NAME=User$' .env; then
  NAME=""
  if [ -t 0 ]; then
    printf 'What name should HARVIS call you? [User] '
    read -r NAME || NAME=""
  fi
  NAME="${NAME:-User}"
  python3 - "$NAME" <<'PY'
import re, sys
from pathlib import Path
name = sys.argv[1]
p = Path(".env")
t = p.read_text(encoding="utf-8")
t = re.sub(r"(?m)^HARVIS_USER_NAME=.*$", lambda m: "HARVIS_USER_NAME=" + name, t)
p.write_text(t, encoding="utf-8")
PY
  echo "HARVIS will call you: $NAME"
fi

# Telegram is optional. If the user gives a token and an ID, send one test
# message so he knows the bot works.
say "5/6 Telegram bot (optional)"
if [ -t 0 ]; then
  printf 'Bot token from @BotFather, or empty to skip: '
  read -r TG_TOKEN || TG_TOKEN=""
  if [ -n "$TG_TOKEN" ]; then
    printf 'Your Telegram user ID (ask @userinfobot): '
    read -r TG_ID || TG_ID=""
    TG_TOKEN="$TG_TOKEN" TG_ID="$TG_ID" python3 - <<'PY'
import os, re
from pathlib import Path
token, tg_id = os.environ["TG_TOKEN"].strip(), os.environ["TG_ID"].strip()
p = Path(".env")
t = p.read_text(encoding="utf-8")
t = re.sub(r"(?m)^TELEGRAM_BOT_TOKEN=.*$", lambda m: "TELEGRAM_BOT_TOKEN=" + token, t)
t = re.sub(r"(?m)^TELEGRAM_ALLOWED_USERS=.*$", lambda m: "TELEGRAM_ALLOWED_USERS=" + tg_id, t)
p.write_text(t, encoding="utf-8")
PY
    echo "Saved the Telegram settings in .env."
    if [ -n "$TG_ID" ]; then
      REPLY=$(curl -s --max-time 20 \
        "https://api.telegram.org/bot$TG_TOKEN/sendMessage" \
        -d chat_id="$TG_ID" \
        -d text="Hello from HARVIS. This bot is ready." 2>&1 || true)
      case "$REPLY" in
        *'"ok":true'*) echo "Test message sent. Check Telegram." ;;
        *) echo "WARN: the test message failed. Check the token and the ID." ;;
      esac
    fi
  else
    echo "Skipped. You can add TELEGRAM_BOT_TOKEN later in .env."
  fi
else
  echo "No terminal to ask, so the Telegram step was skipped."
fi

if [ -x "$HOME/.harvis/bin/harvis-tui" ]; then
  say "6/6 Terminal UI already built"
elif command -v bun >/dev/null || [ -x "$HOME/.bun/bin/bun" ]; then
  say "6/6 Build the terminal UI (clones opencode, takes a few minutes)"
  bash tui/build.sh
else
  say "6/6 Bun is missing, so the terminal UI was not built"
  echo "Install bun:  curl -fsSL https://bun.sh/install | bash"
  echo "Then run:     bash tui/build.sh"
fi

cat <<'EOF'

== Done
Start the Workspace:    .venv/bin/python main.py --workspace
                        -> http://127.0.0.1:18793
Start the terminal UI:  .venv/bin/python main.py     (or ~/.local/bin/harvis)
Telegram bot:           .venv/bin/python -m telegram_bot.bot

Optional: bash setup-opencode.sh adds the HARVIS models and tools to your own
OpenCode install (run `.venv/bin/python main.py --serve` first).

Voice input needs the Silero model (already in audio/) and packages from README.md.
Desktop and phone remote control support GNOME and KDE Wayland portals. Make sure your desktop's
xdg-desktop-portal backend and PipeWire/GStreamer screen-capture plugins are installed; see README.md.
EOF
