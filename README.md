# HARVIS

Harvis, your PC with an assistant living in it.

It's an AI agent that runs on your Linux computer. You can talk to it from the terminal, your phone or Telegram, and ask it to do things: run commands, write code, browse the web, look at your screen, click stuff. Then it tells you when it's done.

Built on [OpenCode](https://github.com/anomalyco/opencode) (MIT).

> [!NOTE]
> I build HARVIS on an Arch-based system. It supports KDE Plasma and GNOME.

## Install

Everything you need to get set up is in this section.

### 1. System packages

Screen reading, desktop control and remote view need these. On Arch:

```bash
sudo pacman -S tesseract tesseract-data-eng wl-clipboard python-gobject at-spi2-core \
  xdg-desktop-portal pipewire gst-plugin-pipewire gst-plugins-good
```

Then the portal for your desktop: `xdg-desktop-portal-kde` for KDE Plasma, or `xdg-desktop-portal-gnome` for GNOME.

### 2. HARVIS

```bash
git clone https://github.com/HaroldMth/harvis.git ~/Harvis && bash ~/Harvis/scripts/install.sh
```

The installer asks what HARVIS should call you and sets everything up. Telegram, API keys and the desktop app are optional, so skip what you don't need.

Then just type:

```bash
harvis
```

> [!NOTE]
> The background services (bridge, phone companion, relay, and Telegram if you added a token) are always on for your user. They start on boot and restart if they crash.

> [!NOTE]
> Only one user account on a PC can run HARVIS at a time, because they'd all use the same ports.

> [!NOTE]
> You don't need an API key to try the terminal UI or the phone app. They start on a free OpenCode model.

> [!NOTE]
> The model I recommend is DeepSeek V4.1 Flash. It's been tested to work well with HARVIS.

### 3. Phone app

1. Download the APK from the [latest release](https://github.com/HaroldMth/harvis/releases/latest) and install it (Android 7.0 or newer).
2. If your PC has a firewall, open the two phone ports:
   ```bash
   sudo ufw allow 18801/tcp && sudo ufw allow 18792/tcp
   ```
3. Ask HARVIS for a pairing link, or make a code yourself:
   ```bash
   cd ~/Harvis && .venv/bin/python -m brain.mobile_companion --pair-code
   ```
4. Open the link on your phone, scan the QR code, or use **Paste link** in the app.

Your phone and PC need to be on the same network. Away from home, use [Tailscale](https://tailscale.com).

> [!NOTE]
> Using a cloned Telegram (Dual apps)? It can't open HARVIS. Use **Paste link** instead.

> [!NOTE]
> If your PC's address changes, say on a new Wi-Fi, pair again.

### 4. Telegram (optional)

Give the installer your bot token from @BotFather and your user ID. Added them to `.env` later? Run the installer again so the Telegram service starts.

> [!NOTE]
> The Telegram bot needs its own model provider key. The free OpenCode model only covers the terminal UI and phone app.

### Updating

```bash
harvis update
```

### Building from source

You only need this if you want to build the terminal UI yourself. It needs [bun](https://bun.sh).

```bash
cd ~/Harvis && bash tui/build.sh
```

> [!NOTE]
> The source has the newest features and fixes, so it may be less stable than a release.

## HARVIS vs. OpenCode

OpenCode is a coding agent. I wanted something that could handle my whole PC, so HARVIS takes OpenCode and goes further.

| | OpenCode gives | HARVIS adds |
|---|---|---|
| **Focus** | Working in your code | Running your computer, code included |
| **Agent** | The agent loop, sessions, shell and file tools, model providers | A persona that knows your name and says what it's about to do |
| **Desktop** | | Screenshots, screen reading, mouse and keyboard, apps, volume, brightness, media |
| **Phone** | | HARVIS Mobile, paired to your PC |
| **Messaging** | | Telegram bot, Gmail, voice |
| **Terminal UI** | The base interface | Work sidebar, plain tool labels, file previews |
| **Helpers** | Built-in subagents | FRIDAY and EDITH |
| **Setup** | | One installer and `harvis update` |

> [!NOTE]
> The terminal UI and phone app use OpenCode's agent loop. The Telegram bot and background daemon use HARVIS's own Python agent.

> [!NOTE]
> HARVIS is my own project. It isn't affiliated with or endorsed by the OpenCode team.

## What it can do

- **Get on with the job.** It uses tools one after another, keeps a checklist and stops when it's finished.
- **Use your shell and files.** Run commands, read and edit files, dig through projects.
- **Browse.** Search the web, read pages, use a headless browser.
- **See and control your desktop.** It can look at your screen and use the mouse and keyboard.
- **Handle the small stuff.** Open apps, change volume or brightness, play music, set timers.
- **Reach you.** Telegram messages, email and voice.
- **Plan first.** On Telegram, bigger jobs get a plan that waits for your OK.
- **Call for backup.** FRIDAY checks your system's health, EDITH digs deeper, and you can spawn your own helpers.

## Terminal UI

- A sidebar showing what it's doing now, which files changed, your model, attachments and activity
- Tool calls in plain words, like "Read a.py"
- Previews for images, diffs, PDFs, logs, audio, video and more
- Works over SSH and tmux

| Keys | What they do |
|---|---|
| `<leader>b` or `alt+b` | Show or hide the sidebar |
| `<leader>t` | Show or hide tool details |
| `<leader>o` | Copy the last tool output |
| `<leader>e` | Jump to the next error |

> [!NOTE]
> The leader key is `ctrl+x` unless you've changed it.

## Phone app

Your PC, from your phone. Works on Android 7.0 and up.

- **Chat** with files, images and your voice, and follow each step as it happens
- **Files**: browse, edit and export
- **Terminal**: Fish, Bash, Zsh and whatever else you have
- **Desktop**: volume, brightness, media and other controls
- **Remote control**: take screenshots or use your desktop live
- **Themes**: HARVIS Dark, Claude Dark, OpenCode Classic, OLED Black, High Contrast and Light

The code lives in [harvis-mobile](https://github.com/HaroldMth/harvis-mobile). Setup is under [Install](#3-phone-app).

> [!NOTE]
> The app won't work unless HARVIS is running on your PC.

## Telegram commands

| Command | What it does |
|---|---|
| `/new` | Start a project session |
| `/sessions`, `/s` | List or switch sessions |
| `/general`, `/g` | Chat outside a project |
| `/plan` | Make a plan and approve it |
| `/fast`, `/mode` | Fast mode, or show the current mode |
| `/voice`, `/v` | Voice settings |
| `/shell`, `/exit` | Open or close a shell |
| `/friday`, `/edith` | Hand a task to a helper |
| `/health` | Check your system |
| `/stop` | Stop the current task |
| `/reset`, `/help` | Reset the chat, or get help |

## Settings

Everything lives in `.env`. Keys can also go in `~/.tokens`, which wins if both have them.

| Variable | For |
|---|---|
| `HARVIS_USER_NAME` | What HARVIS calls you |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USERS` | Telegram |
| `TOKENHARBOR_API_KEY`, `OPENROUTER` | Extra free models |
| `GROQ`, `GEMINI`, `MISTRAL`, ... | Model providers |
| `GMAIL_USER`, `GMAIL_APP_PASSWORD` | Gmail |
| `TAVILY_API_KEY`, `EXA_API_KEY`, `SEARXNG_URL` | Web search |

Your sessions, plans and logs are kept in `~/.harvis/`.

## Safety

HARVIS has real shell access on your machine, so take that seriously.

- Destructive commands like `rm`, `dd` or `shutdown` ask first. If nobody can answer, they're refused.
- Only the Telegram users you list can use the bot.
- Never run it as root.

> [!WARNING]
> The command check is a keyword filter, not a sandbox. `HARVIS_AUTO_APPROVE=1` and `HARVIS_SHELL_UNRESTRICTED=1` switch protections off.

## Add your own tool

Drop a Python file into `tools/plugins/` with a `PLUGIN_SCHEMA` and a `handler`:

```python
PLUGIN_SCHEMA = {
    "name": "hello",
    "description": "Greet someone by name.",
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
    },
}

def handler(args) -> dict:
    return {"success": True, "output": f"Hello, {args.get('name', 'there')}!"}
```

## Project layout

```
main.py         entry point
brain/          agent, model bridge, MCP server, phone companion
tools/          shell, files, browser, desktop tools, plugins
subagents/      FRIDAY, EDITH and the runner
telegram_bot/   Telegram bot
audio/          speech to text and text to speech
tui/            terminal UI patches and build script
scripts/        install and update scripts
tests/          tests
```

## Author

Built by [HaroldMth](https://github.com/HaroldMth). It's one of my favourite things I've made.

## About the AI in this

HARVIS was coded with a lot of help from AI models. I don't consider it AI slop, because the features, code and implementations were planned and checked by a real human being (me). The AI helped me build it; deciding what to build, testing it and complaining until it worked was my part.

Models that helped me:

- Gemini 4 (Hydrogen and Helium)
- Claude Sonnet 5.6
- DeepSeek V4.1 Flash (builds 1017 and 1214)

## License

[MIT](LICENSE)
