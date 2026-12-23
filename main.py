"""HARVIS entry point.

Two modes:

  python main.py --serve       headless bridge daemon (systemd byteai.service):
                               OpenAI-compatible HTTP bridge + MCP tools + IPC.
  python main.py [dir]         interactive HARVIS TUI (rebranded OpenCode):
                               starts the bridge if needed and execs harvis-tui.

No Qt, no Chromium: the desktop GUI (gui.py + ui/) is gone.
"""

from __future__ import annotations

import argparse
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("harvis.main")

# Add workspace directory to path to ensure correct imports
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.append(REPO_ROOT)

from brain import bridge  # noqa: E402
from brain.paths import (  # noqa: E402
    HARVIS_LOGS,
    HARVIS_TUI_BIN,
    TUI_CONFIG_DIR,
    TUI_CONFIG_FILE,
    ensure_dirs,
)
from db.store import init_db  # noqa: E402

WAKEWORD_ENABLED = False  # set True to listen for the "HARVIS" wake word in --serve mode

IPC_SOCKET = "/tmp/harvis.sock"
SESSION_ID = "default_session"


# ── headless voice (IPC / wake word) ─────────────────────────────────────────


def notify(title: str, message: str) -> None:
    try:
        subprocess.run(["notify-send", title, message], timeout=5, check=False)
    except Exception:
        logger.info("%s: %s", title, message)


def handle_voice_query() -> None:
    """Record, transcribe, ask the brain, speak the answer. Headless only."""
    audio_path = None
    try:
        from audio.stt import speech_to_text
        from audio.tts import clean_text_for_tts, stop_tts, text_to_speech
        from audio.vad import VoiceDetector
        from brain.router import ask

        stop_tts()
        with tempfile.NamedTemporaryFile(prefix="harvis-voice-", suffix=".wav", delete=False) as audio_file:
            audio_path = audio_file.name

        recorded = VoiceDetector().listen_and_record(out_path=audio_path, status_callback=lambda _s: None)
        if not recorded:
            logger.info("voice: nothing recorded")
            return

        transcript = speech_to_text(recorded).strip()
        if not transcript:
            logger.info("voice: empty transcript")
            return

        logger.info("voice query: %s", transcript)
        response = ask(SESSION_ID, transcript, mode="normal")
        answer = (response or {}).get("content") or ""
        if answer:
            try:
                text_to_speech(clean_text_for_tts(answer), out_path=os.path.join(tempfile.gettempdir(), "harvis-reply.mp3"))
            except Exception as exc:  # noqa: BLE001 - TTS is optional
                logger.warning("TTS failed: %s", exc)
            notify("HARVIS", answer[:300])
    except Exception as exc:  # noqa: BLE001
        logger.error("voice interaction failed: %s", exc)
    finally:
        if audio_path and os.path.exists(audio_path):
            try:
                os.remove(audio_path)
            except OSError:
                pass


def on_wakeword_detected(clean_prompt: str = "", raw_text: str = "") -> None:
    logger.info("wake word: raw='%s' clean='%s'", raw_text, clean_prompt)
    if clean_prompt and len(clean_prompt) > 2:
        threading.Thread(target=handle_voice_query, daemon=True).start()
    else:
        threading.Thread(target=handle_voice_query, daemon=True).start()


# ── IPC ──────────────────────────────────────────────────────────────────────


def ipc_listener_loop() -> None:
    if os.path.exists(IPC_SOCKET):
        try:
            os.remove(IPC_SOCKET)
        except OSError:
            pass

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(IPC_SOCKET)
        server.listen()
        os.chmod(IPC_SOCKET, 0o666)

        while True:
            try:
                conn, _ = server.accept()
                with conn:
                    data = conn.recv(64).decode("utf-8", errors="ignore").strip()
                    logger.info("IPC trigger: '%s'", data)
                    if data == "voice":
                        threading.Thread(target=handle_voice_query, daemon=True).start()
                    else:
                        notify(
                            "HARVIS",
                            "Bridge is running. Chat in the terminal with: python main.py --tui",
                        )
            except Exception as exc:  # noqa: BLE001
                logger.error("IPC listener error: %s", exc)


# ── serve mode ───────────────────────────────────────────────────────────────


def run_serve(port: int) -> int:
    logger.info("Starting HARVIS headless bridge on 127.0.0.1:%s", port)
    ensure_dirs()
    init_db()
    bridge.ensure_tui_config(f"http://127.0.0.1:{port}/v1")

    try:
        server = bridge.make_server(bridge.DEFAULT_HOST, port)
    except OSError as exc:
        if bridge.is_running(port=port):
            logger.warning("bridge already running on port %s, leaving it alone", port)
            return 0
        logger.error("cannot bind port %s: %s", port, exc)
        return 1

    threading.Thread(target=ipc_listener_loop, daemon=True, name="harvis-ipc").start()

    # Keep the local Workspace API/UI server (127.0.0.1:18793) alive alongside the
    # bridge daemon so TUI attachment cards, interactive viewers, and action buttons always work.
    try:
        from brain import workspace_server

        ws_port = int(os.environ.get("HARVIS_WORKSPACE_PORT", workspace_server.DEFAULT_PORT))
        ws = workspace_server.make_server(workspace_server.DEFAULT_HOST, ws_port)
        threading.Thread(target=ws.serve_forever, daemon=True, name="harvis-workspace").start()
        logger.info("HARVIS workspace ready: http://%s:%s", workspace_server.DEFAULT_HOST, ws_port)
    except OSError as exc:
        logger.info("HARVIS workspace not started (already bound or busy): %s", exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("HARVIS workspace not started: %s", exc)

    wakeword = None
    if WAKEWORD_ENABLED:
        try:
            from audio.wakeword import WakeWordListener

            wakeword = WakeWordListener(on_wakeword_detected)
            wakeword.start()
        except Exception as exc:  # noqa: BLE001 - optional dependency
            logger.warning("wake word listener not started: %s", exc)

    logger.info("HARVIS bridge ready: http://127.0.0.1:%s/v1", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("KeyboardInterrupt received. Exiting...")
    finally:
        server.server_close()
        if wakeword:
            try:
                wakeword.stop()
            except Exception:
                pass
    return 0


# ── TUI mode ─────────────────────────────────────────────────────────────────


def ensure_bridge_process(port: int, timeout: float = 25.0) -> bool:
    """Make sure a bridge daemon answers on 127.0.0.1:port, starting one if needed."""
    if bridge.is_running(port=port):
        return True

    HARVIS_LOGS.mkdir(parents=True, exist_ok=True)
    log_path = HARVIS_LOGS / "bridge.log"
    log_file = open(log_path, "ab", buffering=0)
    subprocess.Popen(
        [sys.executable, os.path.join(REPO_ROOT, "main.py"), "--serve", "--port", str(port)],
        cwd=REPO_ROOT,
        stdout=log_file,
        stderr=log_file,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    logger.info("started bridge daemon, waiting for it to answer (log: %s)", log_path)

    deadline = time.time() + timeout
    while time.time() < deadline:
        if bridge.is_running(port=port):
            return True
        time.sleep(0.3)
    logger.error("bridge did not start; see %s", log_path)
    return False


def build_tui() -> bool:
    script = os.path.join(REPO_ROOT, "tui", "build.sh")
    logger.info("building HARVIS TUI: bash %s", script)
    result = subprocess.run(["bash", script], cwd=REPO_ROOT)
    return result.returncode == 0


def run_tui(directory: str | None, port: int, passthrough: list[str], auto_build: bool) -> int:
    ensure_dirs()
    init_db()

    if not ensure_bridge_process(port):
        return 1
    bridge.ensure_tui_config(f"http://127.0.0.1:{port}/v1")

    binary = HARVIS_TUI_BIN
    if not binary.exists():
        if auto_build or not sys.stdin.isatty():
            if not build_tui():
                logger.error("HARVIS TUI build failed")
                return 1
        else:
            print(
                "HARVIS TUI is not built yet.\n"
                f"Build it once with:  bash {os.path.join(REPO_ROOT, 'tui', 'build.sh')}\n"
                f"Expected binary:      {binary}",
                file=sys.stderr,
            )
            return 1

    TUI_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["OPENCODE_CONFIG"] = str(TUI_CONFIG_FILE)
    env["OPENCODE_CONFIG_DIR"] = str(TUI_CONFIG_DIR)
    env["HARVIS_BRIDGE_URL"] = f"http://127.0.0.1:{port}/v1"
    env.setdefault("HARVIS_WORKSPACE_URL", "http://127.0.0.1:18793")

    argv = [str(binary), *passthrough]
    if directory:
        argv.append(directory)

    logger.info("launching %s", " ".join(argv))
    try:
        os.execvpe(str(binary), argv, env)
    except OSError as exc:
        logger.error("cannot launch %s: %s", binary, exc)
        return 1
    return 0


# ── entry point ──────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="harvis",
        description="HARVIS terminal AI assistant (built on OpenCode)",
    )
    parser.add_argument("directory", nargs="?", help="directory to open the TUI in")
    parser.add_argument("--serve", action="store_true", help="run the headless bridge daemon (systemd)")
    parser.add_argument("--tui", action="store_true", help="run the interactive TUI (default)")
    parser.add_argument("--port", type=int, default=bridge.DEFAULT_PORT, help="bridge port (default 18790)")
    parser.add_argument("--workspace", action="store_true", help="run the HARVIS Workspace web UI (localhost)")
    parser.add_argument("--workspace-port", type=int, default=18793, help="workspace port (default 18793)")
    parser.add_argument("--build", action="store_true", help="build the TUI binary if it is missing")
    args, passthrough = parser.parse_known_args(argv)

    if args.serve:
        return run_serve(args.port)
    if args.workspace:
        from brain import workspace_server
        workspace_server.serve(port=args.workspace_port)
        return 0
    return run_tui(args.directory, args.port, passthrough, args.build)


if __name__ == "__main__":
    sys.exit(main())
