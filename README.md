# HARVIS

A local AI agent for your Linux desktop. Talk to it in a terminal, by voice, or from Telegram. It can run commands, read your screen, click things, browse the web, write code, and report back when the job is done.

The terminal interface is a rebranded build of [OpenCode](https://github.com/anomalyco/opencode) (MIT), so you get its agent loop and TUI. Model calls go through a small local bridge to the HARVIS provider chain, and HARVIS-only tools (screen, desktop, planner, Telegram) are exposed to the agent over MCP.

> **Status:** early, built on an Arch-based Linux setup. Desktop vision and control are Linux-specific (see [Platform notes](#platform-notes)). Live phone remote control uses Wayland portals supported by GNOME and KDE Plasma.

## Features

**Agent**
- Autonomous tool loop with step and time budgets, repeat-action detection, and a full `trace.jsonl` of every run
- The agent decides when it's done (`finish` tool) and keeps its own `task.md` checklist that survives context trimming and restarts
- Provider failover chain with cooldowns, so one dead API doesn't stop a task
- Persistent sessions and project workspaces, restored between conversations
- Planner that writes `BUILD`, `IMPLEMENTATION`, `REFACTOR` or `FIX` plans and waits for your approval in Telegram

**Interfaces**
- **Terminal UI (`harvis-tui`):** works locally and over SSH/tmux, no Qt or Chromium, about 40 MB of RAM
- **Bridge daemon:** OpenAI-compatible HTTP server on `127.0.0.1:18790` plus a stdio MCP server, safe to run under systemd
- **Telegram bot:** chat, run tasks, approve plans, open a live shell
- **Voice:** faster-whisper speech-to-text, Silero VAD, Edge TTS (Google TTS and espeak-ng as fallbacks)
- **Heartbeat daemon (optional):** checks your desktop context now and then and may message you on its own

**Tools** (about 40 built in)
- Shell and files: `shell_exec`, `file_op`, `list_dir`, `session_manager`
- Web: `web_search` (SearXNG), `fetch_url`, `browser_fetch` (headless Playwright, opens a visible window for CAPTCHAs), `open_url`
- Desktop vision and control: `screenshot`, `screenshot_and_analyze`, `analyze_image`, `desktop_look`, `desktop_find`, `desktop_locate_text`, `desktop_click*`, `desktop_type`, `desktop_press_keys`, `desktop_scroll`, `desktop_aim`
- System: `system_info`, `open_app`, `close_app`, `clipboard`, `notify`, `timer`, `volume_control`, `brightness_control`, `media_control`
- Integrations: `send_telegram`, `check_emails`, `send_email` (Gmail), `weather`, `play_song`
- Meta: `spawn_subagent`, `self_improvement_log`

**Subagents**
- **FRIDAY:** system health and log diagnostics
- **EDITH:** deeper analysis and maintenance
- Spawn your own by name. Each runs with an independent context and can consult the others.

## Quickstart

One command (Linux):

```bash
git clone https://github.com/HaroldMth/harvis.git ~/Harvis && bash ~/Harvis/scripts/install.sh
```

The phone app is in the [latest release](https://github.com/HaroldMth/harvis/releases/latest).

### Manual setup

```bash
git clone https://github.com/HaroldMth/Harvis.git
cd Harvis
python -m venv .venv --system-site-packages   # exposes the distro `gi` module
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

cp .env.example .env    # then fill it in

bash tui/build.sh       # builds ~/.harvis/bin/harvis-tui (needs bun)
```

`bun` (`curl -fsSL https://bun.sh/install | bash`) is only needed to build the terminal UI. The build clones OpenCode at a pinned commit into `~/.harvis/src/opencode`, applies `tui/patches/rebrand-harvis.patch`, and installs the binary.

**System packages** (Arch names):

```bash
sudo pacman -S tesseract tesseract-data-eng wl-clipboard python-gobject at-spi2-core \
  xdg-desktop-portal pipewire gst-plugin-pipewire gst-plugins-good
```

For phone live streaming, install the portal backend for the desktop you use:
`xdg-desktop-portal-gnome` for GNOME or `xdg-desktop-portal-kde` for KDE
Plasma. The HARVIS installer installs Python packages, but does not install or
switch your desktop environment or its portal backend.

**Voice model** (needed for voice input):

```bash
curl -L -o audio/silero_vad.onnx \
  https://github.com/snakers4/silero-vad/raw/master/src/silero_vad/data/silero_vad.onnx
```

**Puter speech-to-text fallback** (optional):

```bash
npm install
```

## Run

```bash
python main.py                      # terminal UI (starts the bridge if needed)
python main.py ~/projects/my_app    # terminal UI in a directory
python main.py --serve              # headless bridge daemon (systemd)
python -m telegram_bot.bot          # Telegram bot
python -m brain.heartbeat           # proactive daemon (optional)
python -m brain.heartbeat --force   # fire a single heartbeat now
```

`python main.py` writes `~/.harvis/opencode.json` (provider `harvis` + MCP server `harvis-tools`) and runs `~/.harvis/bin/harvis-tui`. If the binary is missing it prints the build command, or builds it with `--build`.

For a global hotkey, bind `scripts/trigger.sh` in your desktop's shortcut settings. It signals `/tmp/harvis.sock`.

### Bridge and MCP

`brain/bridge.py` serves an OpenAI-compatible API on `127.0.0.1:18790/v1`: `GET /health`, `GET /v1/models`, `POST /v1/chat/completions` (JSON and SSE). OpenCode's messages, `tools`, `tool_calls` and `tool_call_id` fields are forwarded unchanged to the provider chain (Directionally Local pool, then Groq 120B, then Groq Qwen, then Gemini), with the same cooldowns as `brain/router.py`.

`brain/mcp_server.py` is a stdio MCP server (`python -m brain.mcp_server`) that gives the agent HARVIS-only tools: screenshots and screen analysis, `desktop_aim`, `desktop_look`, `desktop_click_*`, `desktop_press_keys`, `desktop_type`, `send_telegram`, clipboard, media and volume control, `weather`, `system_info`, `session_manager`, `battery_status` and `harvis_create_plan`. Shell, file read/write, glob and grep come from OpenCode itself.

## Workspace, attachments and the virtual desktop

HARVIS has four chat surfaces that share one attachment contract: the TUI,
the Telegram bot, the mobile app and the Workspace web UI.

```bash
python main.py --workspace          # http://127.0.0.1:18793
```

* **Attachment cards** — the model calls the MCP tool
  `harvis_send_attachment` with `file_path`, `title`, `summary`, `kind`
  (`auto` by default) and **0-2** buttons `{label, prompt, style, confirm}`.
  Records live in `~/.harvis/attachments/`. Clicking a button logs
  `▶ Action: <label>` and feeds its `prompt` back as a new turn.
* **15 viewer kinds** — markdown, image, html, diff, log, config, table, code,
  audio, video, diagram, pdf, archive, sqlite and a fallback. Reads are
  read-only and sandboxed: secret stores (`~/.tokens`, `~/.ssh`, private keys,
  browser profiles) are denied, archives are never extracted, and SQLite is
  opened with `mode=ro&immutable=1`.
* **Isolated virtual desktop** — `brain/virtual_desktop.py` runs an offscreen
  browser (headless Playwright, or `kwin_wayland --virtual` plus a real Chrome
  driven over CDP) with a persistent profile at `~/.harvis/chrome-profile`.
  It never switches KWin virtual desktops or focuses a window on Harold's live
  screen. Viewers start in **`read_only` (Watch Only)**; **Take Control**
  (`interactive`) enables input, and switching back is one tap. MCP tools:
  `vdesk_status`, `vdesk_start`, `vdesk_stop`, `vdesk_set_mode`,
  `vdesk_open_app`, `vdesk_screenshot`, `vdesk_click`, `vdesk_type`,
  `vdesk_press_keys`, `vdesk_scroll`, `vdesk_record_clip`.
* **Search** — `web_search` tries Tavily (`TAVILY_API_KEY`) then Exa
  (`EXA_API_KEY`) before SearXNG/DuckDuckGo, so routine research avoids
  Google CAPTCHAs.

Companion endpoints (authenticated like every other `/companion/*` route):

```
GET  /companion/attachments
GET  /companion/attachments/<id>/view
GET  /companion/attachments/<id>/raw
POST /companion/attachments/<id>/action   {"index":0,"confirm":false}
GET  /companion/vdesk/status
POST /companion/vdesk/mode                {"mode":"read_only|interactive"}
GET  /companion/vdesk/stream              (MJPEG)
POST /companion/vdesk/input               {"events":[...]}   (403 in read_only)
POST /companion/vdesk/open                {"app":"chrome","url":"..."}
```

Live desktop streaming and input use `xdg-desktop-portal` RemoteDesktop and
ScreenCast with PipeWire/GStreamer. GNOME and KDE Plasma Wayland sessions are
supported when their portal backend and GStreamer PipeWire plugins are
installed. The desktop may ask for screen sharing permission on first use or
after its saved portal permission expires.

## Configuration

Copy `.env.example` to `.env`. Keys can also live in `~/.tokens` (same format), which takes priority over `.env`.

| Variable | Required | Purpose |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | For Telegram | Token from @BotFather |
| `TELEGRAM_ALLOWED_USERS` | For Telegram | Comma-separated user IDs or usernames allowed to use the bot |
| `HARVIS_USER_NAME` | No | What the assistant calls you (default `User`) |
| `GROQ`, `GEMINI`, `POLLINATIONS`, `MISTRAL`, `OMNIROUTE`, ... | At least one provider | LLM provider keys (layer being reworked) |
| `GMAIL_USER`, `GMAIL_APP_PASSWORD` | For Gmail tools | Use a Google App Password |
| `SEARXNG_URL` | For web search | Defaults to `http://localhost:8080` |
| `HARVIS_AUTO_APPROVE` | No | `1` auto-approves destructive commands in non-interactive mode |
| `HARVIS_SHELL_UNRESTRICTED` | No | `1` disables the safety filter in Telegram shell mode |

Runtime state (sessions, plans, logs, the chat database) lives in `~/.harvis/`, not in the repo. Agent limits (step budget, context sizes, timeouts) are constants in `brain/settings.py`.

## Telegram commands

| Command | What it does |
|---|---|
| `/new`, `/newsession` | Start a new project session |
| `/sessions`, `/session`, `/s`, `/sessioninfo` | List, switch to, or inspect sessions |
| `/general`, `/g` | General chat outside a project |
| `/plan` | Generate a plan and approve it with buttons |
| `/fast`, `/mode` | Switch or show the engine mode (`normal` or `fast`) |
| `/shell`, `/sh`, `/exit` | Open or close a persistent shell (every message is a bash command) |
| `/friday`, `/edith` | Hand a task to a subagent |
| `/health` | System health check |
| `/stop`, `/cancel` | Stop the running task |
| `/reset`, `/help` | Reset the conversation, show help |

## Safety model

HARVIS has real shell access on your machine. Treat it that way.

- Commands matching a destructive keyword list (`rm`, `dd`, `mkfs`, `shutdown`, `reboot`, ...) need confirmation. OpenCode asks in the TUI. In daemon or Telegram mode nobody can answer, so they are **denied** unless `HARVIS_AUTO_APPROVE=1`.
- That's a keyword filter, not a sandbox. Don't rely on it to stop a confused or hostile model.
- The Telegram bot fails closed: with `TELEGRAM_ALLOWED_USERS` empty, nobody gets in.
- Telegram shell mode runs commands as your user. `HARVIS_SHELL_UNRESTRICTED=1` removes its safety filter entirely.
- Run it under a normal user account, never as root.

## Writing a plugin

Drop a `.py` file into `tools/plugins/`. It's auto-discovered if it defines `PLUGIN_SCHEMA` and `handler`:

```python
# tools/plugins/hello.py
PLUGIN_SCHEMA = {
    "name": "hello",
    "description": "Greet someone by name.",
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string", "description": "Who to greet"}},
        "required": ["name"],
    },
    "examples": ["say hello to Sam"],
}

def handler(args) -> dict:
    return {"success": True, "output": f"Hello, {args.get('name', 'there')}!"}
```

## Project layout

```
main.py             entry point: --serve bridge daemon, or the terminal UI
config.py           env loading and keys
brain/bridge.py     OpenAI-compatible HTTP bridge for the TUI (port 18790)
brain/mcp_server.py stdio MCP server with HARVIS-only tools
tui/                build.sh + rebrand patch for the OpenCode-based binary
brain/              agent harness, router, providers, planner, heartbeat, state
tools/              tool registry, shell, files, browser, desktop vision, plugins/
subagents/          FRIDAY, EDITH, runner (git-worktree isolation)
telegram_bot/       bot, shell mode, message formatting
audio/              STT, TTS, VAD, optional wake word
db/                 SQLite store (the database file lives under ~/.harvis)
scripts/            hotkey trigger
tests/              pytest suite
```

## Platform notes

- Desktop vision and control target Linux. GNOME support reads monitor layout through Mutter, uses AT-SPI for accessible windows, and uses xdg-desktop-portal for input and phone streaming. Some window focus, cursor feedback, and multi-monitor behavior still depend on compositor-specific utilities and should be checked on the target GNOME session. Without desktop integration, the shell, web, Telegram and file tools still work.
- The wake word is off by default. Set `WAKEWORD_ENABLED = True` in `main.py` and `pip install openwakeword` to try it.

## Contributing

Issues and PRs are welcome. Keep secrets out of commits (`.env` is gitignored).

## License

[MIT](LICENSE)
