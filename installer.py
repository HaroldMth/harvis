#!/usr/bin/env python3
"""HARVIS installer TUI.

Usage:
    pip install textual && python3 installer.py [--dry-run]
"""
import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import (
    Button,
    ContentSwitcher,
    Input,
    Label,
    ProgressBar,
    RadioButton,
    RadioSet,
    RichLog,
    SelectionList,
    Static,
)

ROOT = Path(__file__).resolve().parent
DRY = "--dry-run" in sys.argv
PY = str(ROOT / ".venv/bin/python")
RELEASE_TAG = os.environ.get("HARVIS_RELEASE_TAG", "v1.0.4")
RELEASE_BASE = f"https://github.com/HaroldMth/harvis/releases/download/{RELEASE_TAG}"
HARVIS_HOME = Path.home() / ".harvis"
BIN_DIR = HARVIS_HOME / "bin"
LOCAL_BIN = Path.home() / ".local/bin"
TUI_DIR = HARVIS_HOME / "tui"
CONFIG_FILE = HARVIS_HOME / "opencode.json"
SYSTEMD_DIR = Path.home() / ".config/systemd/user"
APPS_DIR = Path.home() / ".local/share/applications"

LOGO = {
    "left": [
        "██╗  ██╗ █████╗ ██████╗ ",
        "██║  ██║██╔══██╗██╔══██╗",
        "███████║███████║██████╔╝",
        "██╔══██║██╔══██║██╔══██╗",
        "██║  ██║██║  ██║██║  ██║",
        "╚═╝  ╚═╝╚═╝  ╚═╝╚═╝  ╚═╝",
    ],
    "right": [
        "██╗   ██╗██╗███████╗",
        "██║   ██║██║██╔════╝",
        "██║   ██║██║███████╗",
        "╚██╗ ██╔╝██║╚════██║",
        " ╚████╔╝ ██║███████║",
        "  ╚═══╝  ╚═╝╚══════╝",
    ],
}

GO = {
    "left": ["    ", "█  █", "█▀▀█", "█  █"],
    "right": ["    ", "█▀▀▄", "█▀▀▄", "▀  ▀"],
}


def art(a, gap=""):
    t = Text()
    for l, r in zip(a["left"], a["right"]):
        t.append(l + gap, "#71717a")
        t.append(r + "\n", "bold #e4e4e7")
    return t


COMPONENTS = [
    ("Prebuilt HARVIS TUI (recommended, no bun needed)", "tui_prebuilt", True),
    ("Desktop app using Kitty (standalone installer, no sudo)", "desktop_kitty", False),
    ("24/7 background services (bridge, companion, relay, telegram)", "services_247", False),
    ("Auto-reopen HARVIS Kitty window on login/close", "window_respawn", False),
    ("Playwright Chromium (browser tool)", "browser", False),
    ("Silero voice model (local VAD)", "voice", False),
    ("Build TUI from source (needs bun)", "tui_build", False),
]

KEYS = [
    ("TOKENHARBOR_API_KEY", "DeepSeek V4.1 / MiMo Free (Telegram/bridge)"),
    ("OPENROUTER", "Particle-1 Free (Telegram/bridge)"),
    ("TELEGRAM_BOT_TOKEN", "From @BotFather"),
    ("TELEGRAM_ALLOWED_USERS", "Comma-separated numeric IDs"),
    ("GROQ", "Optional fast fallback"),
    ("GEMINI", "Optional vision/fallback"),
]

STEPS = ["welcome", "components", "keys", "install", "done"]


def _find_kitty():
    found = shutil.which("kitty")
    if found:
        return found
    standalone = Path.home() / ".local/kitty.app/bin/kitty"
    if standalone.exists() and os.access(standalone, os.X_OK):
        return str(standalone)
    return None


def _launcher_script():
    return f"""#!/usr/bin/env bash
export OPENCODE_CONFIG="${{OPENCODE_CONFIG:-$HOME/.harvis/opencode.json}}"
export OPENCODE_CONFIG_DIR="${{OPENCODE_CONFIG_DIR:-$HOME/.harvis/tui}}"
export HARVIS_BRIDGE_URL="${{HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}}"
export HARVIS_WORKSPACE_URL="${{HARVIS_WORKSPACE_URL:-http://127.0.0.1:18793}}"
if [ -z "${{HARVIS_REPO:-}}" ]; then
  for _cand in "$HOME/HARVIS" "$HOME/Harvis"; do
    if [ -f "$_cand/scripts/sync-env.py" ]; then HARVIS_REPO="$_cand"; break; fi
  done
  if [ -z "${{HARVIS_REPO:-}}" ] && [ -f "{ROOT}/scripts/sync-env.py" ]; then
    HARVIS_REPO="{ROOT}"
  fi
  unset _cand
fi
export HARVIS_REPO="${{HARVIS_REPO:-$HOME/Harvis}}"
if [ "${{1:-}}" = "update" ]; then
  shift
  if [ -x "$HARVIS_REPO/.venv/bin/python" ] && [ -f "$HARVIS_REPO/scripts/update.py" ]; then
    exec "$HARVIS_REPO/.venv/bin/python" "$HARVIS_REPO/scripts/update.py" "$@"
  fi
  exec python3 "$HARVIS_REPO/scripts/update.py" "$@"
fi
if [ -x "$HARVIS_REPO/.venv/bin/python" ] && [ -f "$HARVIS_REPO/scripts/sync-env.py" ]; then
  "$HARVIS_REPO/.venv/bin/python" "$HARVIS_REPO/scripts/sync-env.py" >/dev/null 2>&1 || true
fi
if [ -z "${{TOKENHARBOR_API_KEY:-}}" ] && [ -f "$HOME/.tokens" ]; then
  _th_key="$(grep -m1 '^TOKENHARBOR_API_KEY=' "$HOME/.tokens" 2>/dev/null | cut -d= -f2-)"
  [ -n "$_th_key" ] && export TOKENHARBOR_API_KEY="$_th_key"
  unset _th_key
fi
exec "$HOME/.harvis/bin/harvis-tui" "$@"
"""


def _tab_script():
    return """#!/usr/bin/env bash
export PATH="$HOME/.local/bin:$PATH"
export OPENCODE_CONFIG="${OPENCODE_CONFIG:-$HOME/.harvis/opencode.json}"
export OPENCODE_CONFIG_DIR="${OPENCODE_CONFIG_DIR:-$HOME/.harvis/tui}"
export HARVIS_BRIDGE_URL="${HARVIS_BRIDGE_URL:-http://127.0.0.1:18790/v1}"
export HARVIS_WORKSPACE_URL="${HARVIS_WORKSPACE_URL:-http://127.0.0.1:18793}"
if command -v fish >/dev/null 2>&1; then
  exec "$(command -v fish)" -i -c 'while true; harvis; sleep 1; end'
fi
exec bash -c 'while true; harvis; sleep 1; done'
"""


def _write_opencode_config(th_key: str, user_name: str = "", openrouter_key: str = ""):
    HARVIS_HOME.mkdir(parents=True, exist_ok=True)
    TUI_DIR.mkdir(parents=True, exist_ok=True)
    svc = TUI_DIR / "service.json"
    if not svc.exists():
        svc.write_text('{ "port": 18791 }\n')
        svc.chmod(0o600)

    # Generate personalized persona.md so every TUI model immediately knows the user's name
    persona_path = TUI_DIR / "persona.md"
    try:
        name = (user_name or "").strip() or os.environ.get("HARVIS_USER_NAME") or "User"
        if not name or name == "User":
            name = os.environ.get("HARVIS_USER_NAME") or "User"
        os.environ["HARVIS_USER_NAME"] = name
        sys.path.insert(0, str(ROOT))
        for mod in ("config", "brain.prompts"):
            sys.modules.pop(mod, None)
        import brain.prompts as _prompts
        text = _prompts.TUI_PERSONA
        persona_path.write_text(text.strip() + "\n", encoding="utf-8")
    except Exception:
        pass

    cfg = {}
    if CONFIG_FILE.exists():
        try:
            cfg = json.loads(CONFIG_FILE.read_text())
        except Exception:
            cfg = {}

    cfg.setdefault("$schema", "https://opencode.ai/config.json")
    cfg.setdefault("model", "opencode/deepseek-v4.1-flash-free")
    cfg.setdefault("theme", "harvis")
    if persona_path.exists():
        instructions = cfg.setdefault("instructions", [])
        if str(persona_path) not in instructions:
            instructions.append(str(persona_path))

    providers = cfg.setdefault("provider", {})
    providers.pop("harvis", None)
    providers.pop("tokenharbor", None)
    if th_key:
        providers["tokenharbor-free"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "Token Harbor Free",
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

    or_key = (openrouter_key or "").strip()
    if or_key:
        providers["openrouter-free"] = {
            "npm": "@ai-sdk/openai-compatible",
            "name": "OpenRouter Free",
            "options": {"baseURL": "https://openrouter.ai/api/v1", "apiKey": or_key},
            "models": {
                "particle-ai/particle-1:free": {
                    "name": "Particle-1 (Free)",
                    "limit": {"context": 1048576, "output": 128000},
                    "tool_call": True,
                },
            },
        }
    else:
        providers.pop("openrouter-free", None)

    if str(cfg.get("model") or "").startswith("harvis/") or not cfg.get("model"):
        cfg["model"] = "tokenharbor-free/deepseek-v4.1-flash:free" if th_key else "opencode/deepseek-v4.1-flash-free"

    cfg.setdefault("mcp", {})["harvis-tools"] = {
        "type": "local",
        "command": [str(ROOT / ".venv/bin/python"), "-m", "brain.mcp_server"],
        "cwd": str(ROOT),
        "environment": {"PYTHONPATH": str(ROOT)},
        "enabled": True,
        "timeout": 120000,
    }

    CONFIG_FILE.write_text(json.dumps(cfg, indent=2) + "\n")
    CONFIG_FILE.chmod(0o600)


def _write_desktop_and_services(want_desktop: bool):
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    SYSTEMD_DIR.mkdir(parents=True, exist_ok=True)
    APPS_DIR.mkdir(parents=True, exist_ok=True)

    launcher = LOCAL_BIN / "harvis"
    launcher.write_text(_launcher_script())
    launcher.chmod(0o755)

    if want_desktop:
        kitty_bin = _find_kitty() or str(Path.home() / ".local/kitty.app/bin/kitty")
        tab = BIN_DIR / "harvis-tab.sh"
        tab.write_text(_tab_script())
        tab.chmod(0o755)

        (HARVIS_HOME / "kitty.conf").write_text(
            "term xterm-256color\n"
            "font_size 11.0\n"
            "tab_bar_min_tabs 1\n"
            "tab_bar_edge top\n"
            "tab_bar_style powerline\n"
            "tab_powerline_style slanted\n"
            'tab_title_template "{index}: {title}"\n'
            "background #0f1117\n"
            "foreground #e6edf3\n"
            "cursor #58a6ff\n"
            "active_tab_foreground #0f1117\n"
            "active_tab_background #58a6ff\n"
            "active_tab_font_style bold\n"
            "inactive_tab_foreground #8b949e\n"
            "inactive_tab_background #161b22\n"
            "window_padding_width 6\n"
            "remember_window_size no\n"
            "initial_window_width 92c\n"
            "initial_window_height 24c\n"
            "confirm_os_window_close 0\n"
            "enable_audio_bell no\n"
            f"map ctrl+shift+t launch --type=tab --tab-title=HARVIS {tab}\n"
        )
        (HARVIS_HOME / "kitty-session.conf").write_text(
            f"new_tab HARVIS\ncd ~\nlaunch {tab}\n"
        )

        win_sh = BIN_DIR / "launch-harvis-window.sh"
        win_sh.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'export PATH="$HOME/.local/bin:$PATH"\n'
            f'exec "{kitty_bin}" --class harvis-tui --title HARVIS '
            '--config "$HOME/.harvis/kitty.conf" '
            '--session "$HOME/.harvis/kitty-session.conf"\n'
        )
        win_sh.chmod(0o755)

        (APPS_DIR / "harvis-tui.desktop").write_text(
            "[Desktop Entry]\n"
            "Name=HARVIS\n"
            "GenericName=HARVIS Terminal Assistant\n"
            "Comment=Dedicated HARVIS Terminal Window\n"
            f"Exec={win_sh}\n"
            f"Icon={HARVIS_HOME / 'harvis-icon.png'}\n"
            "Terminal=false\n"
            "Type=Application\n"
            "Categories=System;TerminalEmulator;\n"
            "StartupWMClass=harvis-tui\n"
        )

    uid = os.getuid()
    display = os.environ.get("DISPLAY", ":0")
    wayland = os.environ.get("WAYLAND_DISPLAY", "")
    xdg_rt = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{uid}")
    dbus_address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", f"unix:path={xdg_rt}/bus")

    (SYSTEMD_DIR / "harvis-bridge.service").write_text(
        "[Unit]\nDescription=HARVIS Bridge Daemon\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        f"[Service]\nType=simple\nWorkingDirectory={ROOT}\n"
        f"ExecStart={PY} main.py --serve\nRestart=always\nRestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n\n[Install]\nWantedBy=default.target\n"
    )
    (SYSTEMD_DIR / "harvis-telegram.service").write_text(
        "[Unit]\nDescription=HARVIS Telegram Bot\n"
        "After=network-online.target\nWants=network-online.target\n\n"
        f"[Service]\nType=simple\nWorkingDirectory={ROOT}\n"
        f"ExecStart={PY} -m telegram_bot.bot\nRestart=always\nRestartSec=5\n"
        "Environment=PYTHONUNBUFFERED=1\n\n[Install]\nWantedBy=default.target\n"
    )
    (SYSTEMD_DIR / "harvis-companion.service").write_text(
        "[Unit]\nDescription=HARVIS Mobile Desktop Companion\n"
        "After=network.target graphical-session.target\n\n"
        f"[Service]\nType=simple\nWorkingDirectory={ROOT}\n"
        f'Environment="DISPLAY={display}"\n'
        f'Environment="WAYLAND_DISPLAY={wayland}"\n'
        f'Environment="XDG_RUNTIME_DIR={xdg_rt}"\n'
        f'Environment="DBUS_SESSION_BUS_ADDRESS={dbus_address}"\n'
        f"ExecStart={PY} -m brain.mobile_companion --host 0.0.0.0 --port 18792\n"
        "Restart=always\nRestartSec=3\n\n[Install]\nWantedBy=default.target\n"
    )
    (SYSTEMD_DIR / "harvis-lan-relay.service").write_text(
        "[Unit]\nDescription=HARVIS LAN Relay (0.0.0.0:18801 -> 127.0.0.1:18791)\n"
        "After=network.target\n\n"
        f"[Service]\nType=simple\nExecStart={PY} {ROOT / 'scripts/lan-relay.py'}\n"
        "Restart=always\nRestartSec=2\n\n[Install]\nWantedBy=default.target\n"
    )
    if want_desktop:
        (SYSTEMD_DIR / "harvis-window.service").write_text(
            "[Unit]\nDescription=HARVIS Dedicated Terminal Window (Kitty + HARVIS TUI)\n"
            "After=graphical-session.target harvis-bridge.service\n"
            "Wants=harvis-bridge.service\nStartLimitIntervalSec=0\n\n"
            f"[Service]\nType=simple\nWorkingDirectory={Path.home()}\n"
            f"ExecStart={BIN_DIR / 'launch-harvis-window.sh'}\n"
            "Restart=always\nRestartSec=2\n\n[Install]\nWantedBy=default.target\n"
        )


def plan(picked, has_tg_token: bool):
    s = [("Port check", "python3 scripts/check-ports.py", False)]
    if not (ROOT / ".venv").exists():
        s.append(("Python venv", "python3 -m venv --system-site-packages .venv", False))
    else:
        s.append(("Python venv", "sed -i 's/^include-system-site-packages = false/include-system-site-packages = true/' .venv/pyvenv.cfg", False))
    s.append(("Python packages", f"{PY} -m pip install -r requirements.txt", False))
    s.append(
        (
            "SQLite database",
            f'{PY} -c "from db.store import init_db; init_db(); print(\'DB OK\')"',
            False,
        )
    )
    if "tui_prebuilt" in picked and not (BIN_DIR / "harvis-tui").exists():
        s.append(
            (
                "Prebuilt HARVIS TUI",
                f"mkdir -p {shlex.quote(str(BIN_DIR))} /tmp/harvis-tui-dl "
                f"&& curl -fL {RELEASE_BASE}/harvis-tui-linux-x64.tar.gz -o /tmp/harvis-tui-dl/tui.tar.gz "
                "&& tar -xzf /tmp/harvis-tui-dl/tui.tar.gz -C /tmp/harvis-tui-dl "
                f"&& cp /tmp/harvis-tui-dl/harvis-tui-linux-x64/harvis-tui {shlex.quote(str(BIN_DIR / 'harvis-tui'))} "
                f"&& chmod +x {shlex.quote(str(BIN_DIR / 'harvis-tui'))} "
                "&& rm -rf /tmp/harvis-tui-dl",
                False,
            )
        )
    if "tui_build" in picked:
        s.append(("Build TUI from source", "bash tui/build.sh", False))
    if "desktop_kitty" in picked:
        if not (HARVIS_HOME / "harvis-icon.png").exists():
            s.append(
                (
                    "HARVIS app icon",
                    f"mkdir -p {shlex.quote(str(HARVIS_HOME))} && curl -fsSL {RELEASE_BASE}/harvis-icon.png -o {shlex.quote(str(HARVIS_HOME / 'harvis-icon.png'))}",
                    False,
                )
            )
        if not _find_kitty():
            s.append(
                (
                    "Kitty standalone",
                    "curl -fL https://sw.kovidgoyal.net/kitty/installer.sh | sh /dev/stdin launch=n",
                    False,
                )
            )
    if "browser" in picked:
        s.append(("Playwright Chromium", f"{PY} -m playwright install chromium", False))
    if "voice" in picked and not (ROOT / "audio/silero_vad.onnx").exists():
        s.append(
            (
                "Silero voice model",
                "curl -fL -o audio/silero_vad.onnx https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx",
                False,
            )
        )
    if "services_247" in picked:
        units = "harvis-bridge.service harvis-companion.service harvis-lan-relay.service"
        if has_tg_token:
            units += " harvis-telegram.service"
        s.append(
            (
                "Enable 24/7 services",
                "systemctl --user disable --now harvis-lan-relay.socket 2>/dev/null || true; "
                f"systemctl --user daemon-reload && systemctl --user enable --now {units} "
                '&& (loginctl enable-linger "$USER" 2>/dev/null || true)',
                False,
            )
        )
    if "window_respawn" in picked and "desktop_kitty" in picked:
        s.append(
            (
                "Enable Kitty auto-respawn",
                "systemctl --user daemon-reload && systemctl --user enable --now harvis-window.service",
                False,
            )
        )
    return s


def save_env(path: Path, values: dict):
    """Update only the given keys, preserving every other line."""
    if not path.exists():
        example = ROOT / ".env.example"
        path.write_text(example.read_text() if path.name == ".env" and example.exists() else "")
    lines = path.read_text().splitlines()
    for key, val in values.items():
        new = f"{key}={val}"
        hits = [i for i, l in enumerate(lines) if l.removeprefix("export ").startswith(key + "=")]
        if hits:
            for i in hits:
                lines[i] = new
        else:
            lines.append(new)
    path.write_text("\n".join(lines) + "\n")
    path.chmod(0o600)


def _read_env_value(key: str) -> str:
    env = ROOT / ".env"
    if not env.exists():
        return ""
    for line in env.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if line.startswith(key + "="):
            val = line.split("=", 1)[1].strip().strip('"').strip("'")
            return "" if val == "User" else val
    return ""


class Installer(App):
    CSS = """
    Screen {
        background: #121214;
        color: #e4e4e7;
        align: center middle;
    }
    #box {
        width: 82;
        max-width: 100%;
        height: 100%;
        max-height: 36;
        background: #18181b;
        border: solid #2c2c34;
        padding: 1 2;
    }
    #logo { height: 7; margin-bottom: 1; }
    #subtitle { color: #8a8a93; margin-bottom: 1; }
    ContentSwitcher { height: 1fr; }
    Label { color: #a1a1aa; margin-bottom: 1; }
    SelectionList {
        background: #121214;
        border: solid #2c2c34;
        color: #e4e4e7;
        height: 1fr;
    }
    RadioSet {
        background: #121214;
        border: solid #2c2c34;
        margin-bottom: 1;
    }
    Input {
        background: #121214;
        border: solid #2c2c34;
        color: #e4e4e7;
        margin-bottom: 1;
    }
    Input:focus { border: solid #52525b; }
    ProgressBar { margin: 1 0; }
    RichLog {
        height: 1fr;
        background: #121214;
        border: solid #2c2c34;
        color: #d4d4d8;
    }
    #nav {
        height: 3;
        align-horizontal: right;
        margin-top: 1;
    }
    Button {
        margin-left: 1;
        background: #27272a;
        color: #e4e4e7;
        border: solid #3f3f46;
    }
    Button.-primary {
        background: #e4e4e7;
        color: #121214;
        border: solid #e4e4e7;
    }
    """

    BINDINGS = [("escape", "back", "Back"), ("ctrl+q", "quit", "Quit")]
    step = 0
    failed = []

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="box", can_focus=False):
            yield Static(art(LOGO), id="logo")
            with ContentSwitcher(initial="welcome"):
                yield Static(
                    "Set up HARVIS on this machine.\n\n"
                    "• Repo detected at: " + str(ROOT) + "\n"
                    "• Prebuilt TUI bundles OpenCode free models (no API keys needed for TUI/Mobile).\n"
                    "• If you skip the Kitty desktop app, just launch HARVIS anytime by typing `harvis`.\n"
                    + ("\n[Dry run mode: no files or services will be changed.]" if DRY else ""),
                    id="welcome",
                )
                with VerticalScroll(id="components"):
                    yield Label("Select components (space toggles, enter advances):")
                    yield SelectionList(*COMPONENTS)
                with VerticalScroll(id="keys"):
                    yield Label("Optional keys (leave empty to keep existing or skip):")
                    with RadioSet(id="target"):
                        yield RadioButton(".env in repo (recommended)", value=True)
                        yield RadioButton("~/.tokens (overrides .env)")
                    yield Input(value=_read_env_value("HARVIS_USER_NAME"), placeholder="HARVIS_USER_NAME (what HARVIS calls you)", id="HARVIS_USER_NAME")
                    for key, hint in KEYS:
                        yield Input(placeholder=f"{key} — {hint}", password=True, id=key)
                with VerticalScroll(id="install"):
                    yield Label("Installing...", id="status")
                    yield ProgressBar(show_eta=False)
                    yield RichLog(wrap=True)
                yield Static(id="done")
            with Horizontal(id="nav"):
                yield Button("Back", id="back", disabled=True)
                yield Button("Next", id="next", variant="primary")

    def show(self, i: int):
        self.step = i
        self.query_one(ContentSwitcher).current = STEPS[i]
        self.query_one("#back").disabled = i not in (1, 2)
        nxt = self.query_one("#next", Button)
        nxt.label = {2: "Install", 4: "Exit"}.get(i, "Next")
        nxt.disabled = i == 3

    def action_back(self):
        if self.step in (1, 2):
            self.show(self.step - 1)

    def on_button_pressed(self, e: Button.Pressed):
        if e.button.id == "back":
            self.action_back()
        elif self.step == 4:
            self.exit()
        else:
            self.show(self.step + 1)
            if self.step == 3:
                self.install()

    @work(exclusive=True)
    async def install(self):
        log = self.query_one(RichLog)
        bar = self.query_one(ProgressBar)
        values = {i.id: i.value.strip() for i in self.query(Input) if i.value.strip()}
        picked = set(self.query_one(SelectionList).selected)
        target = ROOT / ".env" if self.query_one("#target", RadioSet).pressed_index == 0 else Path.home() / ".tokens"
        has_tg = bool(values.get("TELEGRAM_BOT_TOKEN"))
        steps = plan(picked, has_tg)
        bar.update(total=len(steps) + 2)
        self.failed = []

        # Write launcher, opencode.json, desktop files, and systemd unit files
        self.query_one("#status", Label).update("Writing config & launcher")
        if DRY:
            log.write(f"[dry-run] write {LOCAL_BIN / 'harvis'}, {CONFIG_FILE}, systemd units (desktop={'desktop_kitty' in picked})")
        else:
            try:
                env_file = ROOT / ".env"
                if not env_file.exists():
                    example = ROOT / ".env.example"
                    env_file.write_text(example.read_text() if example.exists() else "")
                    env_file.chmod(0o600)
                if values:
                    save_env(target, values)
                _write_opencode_config(
                    values.get("TOKENHARBOR_API_KEY", ""),
                    values.get("HARVIS_USER_NAME", ""),
                    values.get("OPENROUTER", ""),
                )
                _write_desktop_and_services("desktop_kitty" in picked)
                if (ROOT / "scripts/sync-env.py").exists():
                    subprocess.run([PY, str(ROOT / "scripts/sync-env.py")], cwd=ROOT, check=False)
                log.write(f"wrote {CONFIG_FILE} (MCP cwd: {ROOT})")
                log.write(f"wrote {LOCAL_BIN / 'harvis'}")
            except Exception as err:
                self.failed.append(f"Config write ({err})")
                log.write(Text(f"error: {err}", "#f87171"))
        bar.advance(1)

        for title, cmd, interactive in steps:
            self.query_one("#status", Label).update(title)
            log.write(Text(f"$ {cmd}", "#a1a1aa"))
            try:
                code = 0 if DRY else await self.run_cmd(cmd, interactive, log)
            except Exception as err:
                log.write(Text(str(err), "#f87171"))
                code = 1
            if code:
                self.failed.append(f"{title} (exit {code})")
                if title in ("Python venv", "Python packages"):
                    break
            bar.advance(1)

        log.write(f"keys: {', '.join(values) or 'none'} -> {target}")
        bar.advance(1)

        done = art(GO, "  ")
        if self.failed:
            done.append("\nFinished with errors:\n" + "\n".join(self.failed), "#f87171")
        else:
            done.append("\nDone.\n", "#e4e4e7")
            done.append("  • Launch TUI:    harvis\n", "#a1a1aa")
            done.append(f"  • Pair mobile:   {PY} -m brain.mobile_companion --pair-code\n", "#a1a1aa")
            if "services_247" not in picked:
                done.append(
                    "  - Enable 24/7:   systemctl --user enable --now harvis-bridge harvis-companion harvis-lan-relay\n",
                    "#a1a1aa",
                )
            done.append("  - Update:        harvis update\n", "#a1a1aa")
            done.append('  - PATH:          export PATH="$HOME/.local/bin:$PATH"\n', "#a1a1aa")
            done.append("  - Firewall:      ufw allow 18801/tcp && ufw allow 18792/tcp\n", "#a1a1aa")
            done.append("  - GNOME/KDE:     install your xdg-desktop-portal backend + PipeWire/GStreamer plugins (README)\n", "#a1a1aa")
        self.query_one("#done", Static).update(done)
        await asyncio.sleep(1.0)
        self.show(4)

    async def run_cmd(self, cmd: str, interactive: bool, log: RichLog):
        if interactive:
            with self.suspend():
                return os.system(f"cd {shlex.quote(str(ROOT))} && {cmd}")
        p = await asyncio.create_subprocess_shell(
            cmd,
            cwd=ROOT,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            limit=1 << 20,
        )
        async for line in p.stdout:
            log.write(Text.from_ansi(line.decode(errors="replace").rstrip()))
        return await p.wait()


if __name__ == "__main__":
    Installer().run()
