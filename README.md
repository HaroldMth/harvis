# HARVIS 🤖⚡
### Autonomous Desktop AI Engineer & Personal Operating System Agent

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![Platform Linux](https://img.shields.io/badge/platform-Linux%20%7C%20Arch%20%7C%20Ubuntu-orange.svg)](https://archlinux.org/)
[![Telegram Bot](https://img.shields.io/badge/telegram-control%20interface-2CA5E0.svg?logo=telegram)](https://telegram.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

**HARVIS** is an autonomous desktop AI assistant and agentic software engineer that lives on your local Linux machine. It is designed to be controlled remotely through **Telegram**, by voice with a local **Voice Activity Detection & Speech pipeline**, or locally through an interactive desktop GUI.

Unlike simple chatbots, HARVIS is an agent: it reads and modifies files, executes terminal commands, manages background processes, investigates errors, takes screenshots and controls the GUI via computer vision, and drafts complete architectural implementation plans before touching production code.

---

## 🌟 Key Capabilities

### 1. 📋 Autonomous Planning Engine (Option A)
Before undertaking any multi-step task, HARVIS can draft a full architectural specification in `.harvis/plans/<plan_slug>/<PLAN_TYPE>.md`:
* **Auto-Selected Plan Types:**
  * `BUILD_PLAN.md` — Creating new features, modules, or tools from scratch.
  * `IMPLEMENTATION_PLAN.md` — Modifying code, wiring APIs, or extending functionality.
  * `REFACTOR_PLAN.md` — Cleaning codebases, restructuring directories, or optimizing performance.
  * `FIX_PLAN.md` — Investigating deep bugs, regressions, or system issues.
* **Interactive Approval on Telegram:**
  * Displays an executive summary (Objectives, Architecture, Phases, Risks).
  * **`[ 📄 Get Full Plan (.md) ]`** — Sends the full Markdown file as a document directly into the chat.
  * **`[ 🚀 Proceed ]`** — Approves the plan and starts execution, preloading the checklist into the live status progress bar.
  * **`[ 🛑 Cancel ]`** — Aborts without changing any files or running commands.
  * **Interactive Revisions:** Send feedback via text to have HARVIS update the plan and re-issue the card.

### 2. ⚡ Multi-Model Router & Failover Engine
* **Multi-Account Directionally Local (GPT-6.1 Sol / GPT-6 Luna):** Automated OAuth token refresh against `/v1/token/refresh` and account failover across multiple configuration profiles.
* **Groq Inference:** Ultra-fast responses with native `<think>` reasoning token extraction for models like `openai/gpt-oss-120b`.
* **Zero Downtime Fallback Chain:** Automatic circuit breaker that isolates failing providers and falls back gracefully to Gemini, Mistral, or OpenRouter.

### 3. 📱 Premium Telegram Bot Interface
* **Real-time Streaming:** Token streaming, thinking blocks, and dynamic progress bars.
* **Ephemeral Command Cards:** Live terminal output cards that stream stdout/stderr during command execution and vanish cleanly the second the answer arrives.
* **Background Process Manager:** Spawn long-running commands, inspect live logs with `[ 📋 View Logs ]`, and terminate background daemons with `[ 🛑 Kill Command ]`.
* **Session & Workspace Management:** Switch between isolated workspace contexts (`/new`, `/sessions`, `/session <id>`).

### 4. 🖥️ Desktop & OS Autopilot
* **Autonomous Shell & Live Inspection:** Safe subprocess execution with timeout management and cancellation support.
* **Persistent Bash Shell Mode (`/shell`):** Turn Telegram into an interactive SSH-like terminal session with directory tracking.
* **Eyes & Vision:** Screen capture and coordinate-based visual analysis for desktop GUI automation.

### 5. 🎙️ Local Voice & Audio Pipeline
* **Silero VAD (Voice Activity Detection):** Zero-latency voice wake and continuous listening.
* **Speech-to-Text:** Whisper and Puter STT integration.
* **Text-to-Speech:** Natural audio synthesis via Fish Audio, Edge-TTS, and Kokoro ONNX.

---

## 🏗️ Architecture

```mermaid
flowchart TD
    User([User: Telegram / Voice / GUI]) --> Interface{Interface Layer}
    
    Interface -->|Telegram Bot| TG[telegram_bot/bot.py]
    Interface -->|Voice & VAD| Audio[audio/vad.py + audio/stt.py]
    Interface -->|Desktop GUI| GUI[gui.py]
    
    TG --> Brain[brain/router.py]
    Audio --> Brain
    GUI --> Brain
    
    Brain --> Planner[brain/planner.py<br/>.harvis/plans/]
    Brain --> Router[Model Router & Providers<br/>DL Sol / Luna / Groq / Gemini]
    Brain --> Harness[Agent Harness<br/>brain/harness.py]
    
    Harness --> Tools[Tool Registry]
    Tools --> Shell[tools/system.py<br/>shell_exec & processes]
    Tools --> Code[tools/code.py<br/>file operations & AST]
    Tools --> Vision[tools/eyes.py<br/>screenshots & mouse/keyboard]
    Tools --> DB[(db/store.py<br/>SQLite History & State)]
```

---

## 🚀 Quickstart & Installation

### 1. Prerequisites
- **Linux** (Arch Linux, Ubuntu, Debian, or Fedora recommended)
- **Python 3.10+**
- `ffmpeg` (for voice and audio features)

### 2. Clone and Setup Environment

```bash
# Clone the repository
git clone https://github.com/HaroldMth/HARVIS.git
cd HARVIS

# Create and activate a Python virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### 3. Configure Environment Variables

Copy the example environment template:
```bash
cp .env.example .env
```

Edit `.env` (or `~/.tokens`):
```ini
# Telegram Bot Configuration
TELEGRAM_BOT_TOKEN="your_telegram_bot_token"
TELEGRAM_ALLOWED_USERS="your_telegram_user_id"

# At least one LLM Provider Key
GROQ="your_groq_api_key"
GEMINI="your_gemini_api_key"
OPENROUTER="your_openrouter_api_key"
```

> **Tip:** You can obtain your Telegram User ID by sending `/start` to `@userinfobot` on Telegram.

---

## 💻 Running HARVIS

### Option A: Telegram Bot Interface (Headless / Server Mode)

Run the Telegram bridge directly:
```bash
python3 -m telegram_bot.bot
```

### Option B: Systemd User Services (Auto-start on Boot)

HARVIS can run 24/7 in the background via systemd:

1. Create `~/.config/systemd/user/byteai.service`:
   ```ini
   [Unit]
   Description=HARVIS Assistant Core Service
   After=network.target

   [Service]
   Type=simple
   WorkingDirectory=/path/to/HARVIS
   ExecStart=/path/to/HARVIS/.venv/bin/python main.py
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=default.target
   ```

2. Create `~/.config/systemd/user/byteai-telegram.service`:
   ```ini
   [Unit]
   Description=HARVIS Telegram Bot Bridge Service
   After=network.target byteai.service

   [Service]
   Type=simple
   WorkingDirectory=/path/to/HARVIS
   ExecStart=/path/to/HARVIS/.venv/bin/python -m telegram_bot.bot
   Restart=always
   RestartSec=5

   [Install]
   WantedBy=default.target
   ```

3. Enable and start:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now byteai byteai-telegram
   ```

### Option C: Desktop GUI Mode

```bash
python3 main.py
```

---

## 🕹️ Telegram Commands Reference

| Command | Description |
| :--- | :--- |
| `/plan <task>` | Draft an architectural `.md` plan in `.harvis/plans/` with interactive approval |
| `/new [title]` | Create and switch to a dedicated project workspace session |
| `/sessions` | Interactive session manager with switcher buttons |
| `/session <id>` | Switch to a specific session by ID |
| `/sessioninfo` | View current session memory, notes, and directory |
| `/general` | Return to the general scratchpad workspace |
| `/shell` | Enter persistent interactive Bash terminal mode |
| `/mode [normal/fast/deep]` | Switch between active model routing profiles |
| `/fast <query>` | One-shot prompt evaluated on the ultra-fast lightweight engine |
| `/stop` | Abort running generation and terminate active shell commands |
| `/reset` | Clear active session memory if confused |
| `/health` | Run hardware and system metric diagnostics (CPU, RAM, Disk) |

---

## 📂 Project Structure

```text
HARVIS/
├── audio/               # Voice Activity Detection (Silero), STT, and TTS
├── brain/               # LLM router, harness, planner, and state managers
│   ├── harness.py       # Autonomous agent loop, checkpointer, and trace logger
│   ├── paths.py         # Central path definitions and ~/.harvis directory setup
│   ├── planner.py       # Architectural Plan Engine (Option A)
│   ├── providers.py     # Directionally Local, Groq, Gemini, and Mistral drivers
│   └── router.py        # Circuit breaker, intent classification, and failover logic
├── db/                  # SQLite storage, chat history, and session metadata
├── telegram_bot/        # Telegram UI, live command cards, and button callbacks
│   ├── bot.py           # Main Telegram application and command handlers
│   ├── shell_mode.py    # Interactive persistent bash shell mode
│   ├── tg_io.py         # Async rate-limiting and bulk message deletion
│   └── tg_ui.py         # Card renderers, progress bars, and log drawers
├── tools/               # Agent tool implementations
│   ├── code.py          # AST and file reading/editing tools
│   ├── desktop.py       # Mouse, keyboard, and screen automation
│   ├── eyes.py          # Vision and screenshot analysis
│   ├── registry.py      # Dynamic tool registration and dispatch
│   └── system.py        # Live subprocess execution and daemon tracking
├── tests/               # Pytest automated test suite
├── config.py            # Environment and token management
├── main.py              # Desktop GUI and core application entrypoint
└── requirements.txt     # Python dependencies
```

---

## 🧪 Testing

Run the full pytest suite to verify agent harness, router, and planner mechanics:

```bash
pytest tests/ -v
```

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).
