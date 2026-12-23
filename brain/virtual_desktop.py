"""Isolated virtual desktop + persistent offscreen Chrome for HARVIS.

This module gives HARVIS (and any viewer: Workspace Web UI, mobile app, MCP,
TUI) a *separate* desktop that never touches Harold's live session:

  * **backend=playwright** (default) — a headless Chromium with a persistent
    profile at ``~/.harvis/chrome-profile``. Fully offscreen: no window, no
    focus, no portal prompt.
  * **backend=wayland** — ``kwin_wayland --virtual`` starts an isolated
    compositor on its own ``WAYLAND_DISPLAY`` socket; a real Chrome is launched
    inside it, then driven over CDP. Nothing is mapped to the live output, and
    no KWin virtual-desktop switch or focus call is ever made.

Both backends expose the same API: MJPEG frames, pointer/keyboard input,
app/URL open, screenshot and short clip recording. The input path is **locked
to ``read_only`` by default**; ``interactive`` must be chosen explicitly
("Take Control") and is rejected otherwise.

The sync Playwright API is owned by one worker thread; every public method
submits a callable and waits, so HTTP handler threads never share it.
"""

from __future__ import annotations

import base64
import logging
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

LOG = logging.getLogger("harvis.vdesk")

HARVIS_DIR = Path.home() / ".harvis"
PROFILE_DIR = HARVIS_DIR / "chrome-profile"
LIVE_CHROME_DIR = Path.home() / ".config" / "google-chrome"
VDESK_DIR = HARVIS_DIR / "vdesk"
DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 800
IDLE_SLEEP_SECONDS = 120.0
MAX_EVENTS = 200

VALID_MODES = ("read_only", "interactive")


class VDeskError(RuntimeError):
    """The virtual desktop could not start or apply an operation."""


# ── profile seeding (never clobber the live Chrome) ──────────────────────────

_CLONE_SKIP = {"SingletonLock", "SingletonSocket", "SingletonCookie", "Lock", "lockfile"}


def seed_profile(from_live: bool = False) -> Path:
    """Create the isolated profile dir.

    ``from_live`` copies a *safe* subset of the live profile once (never touches
    the live SingletonLock). The copy is skipped entirely if the isolated
    profile already exists, so Harold's session is never modified.
    """
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    marker = PROFILE_DIR / ".harvis-seeded"
    if marker.exists() or not from_live or not LIVE_CHROME_DIR.is_dir():
        return PROFILE_DIR
    target_default = PROFILE_DIR / "Default"
    try:
        if not target_default.exists():
            shutil.copytree(
                LIVE_CHROME_DIR / "Default",
                target_default,
                ignore=shutil.ignore_patterns(*_CLONE_SKIP),
                dirs_exist_ok=True,
            )
        for name in ("Local State", "Preferences"):
            src = LIVE_CHROME_DIR / name
            if src.is_file() and not (PROFILE_DIR / name).exists():
                shutil.copy2(src, PROFILE_DIR / name)
        marker.write_text("seeded\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - seeding is optional
        LOG.warning("profile seed skipped: %s", exc)
    return PROFILE_DIR


# ── Playwright worker (one owner thread) ─────────────────────────────────────

class _PlaywrightWorker:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._error = ""

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
        except Exception as exc:  # noqa: BLE001
            self._error = f"playwright unavailable: {exc}"
            self._ready.set()
            return
        self._ready.set()
        while True:
            fn = self._q.get()
            if fn is None:
                break
            try:
                fn()
            except Exception:  # noqa: BLE001
                LOG.exception("vdesk worker task failed")

    def ensure_thread(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="harvis-vdesk-pw", daemon=True)
            self._thread.start()
            self._ready.wait(20)
            if self._error:
                raise VDeskError(self._error)

    def call(self, fn, timeout: float = 60.0):
        self.ensure_thread()
        out: dict = {}

        def task():
            try:
                out["value"] = fn()
            except Exception as exc:  # noqa: BLE001
                out["error"] = exc

        self._q.put(task)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if "value" in out:
                return out["value"]
            if "error" in out:
                raise VDeskError(str(out["error"]))
            time.sleep(0.01)
        raise VDeskError("playwright operation timed out")

    def shutdown(self) -> None:
        if self._thread is None:
            return
        self._q.put(None)
        self._thread.join(timeout=3)


# ── the virtual desktop ──────────────────────────────────────────────────────

class VirtualDesktop:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._mode = "read_only"
        self._backend = "playwright"
        self._running = False
        self._worker = _PlaywrightWorker()
        self._kwin_proc: subprocess.Popen | None = None
        self._chrome_proc: subprocess.Popen | None = None
        self._socket_name = ""
        self._cdp_port = 0
        self._width = DEFAULT_WIDTH
        self._height = DEFAULT_HEIGHT
        self.last_error = ""
        self._last_activity = time.time()

        # frame streaming
        self._cv = threading.Condition()
        self._frame = b""
        self._seq = 0
        self._viewers = 0
        self._stream_thread: threading.Thread | None = None
        self._stream_stop = threading.Event()
        self._last_viewer_left = 0.0

    # ── mode ─────────────────────────────────────────────────────────────
    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> str:
        mode = str(mode or "").strip().lower()
        if mode not in VALID_MODES:
            raise VDeskError(f"invalid mode {mode!r}; use read_only or interactive")
        with self._lock:
            self._mode = mode
            self._last_activity = time.time()
        LOG.info("vdesk mode -> %s", mode)
        return mode

    # ── lifecycle ────────────────────────────────────────────────────────
    def start(self, backend: str = "playwright", width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT) -> dict:
        backend = backend if backend in ("playwright", "wayland") else "playwright"
        with self._lock:
            if self._running and backend == self._backend:
                return self.status()
            self._backend = backend
            self._width = max(320, min(2560, int(width)))
            self._height = max(240, min(1600, int(height)))
            try:
                if backend == "wayland":
                    self._start_wayland()
                else:
                    self._start_playwright()
                self._running = True
                self.last_error = ""
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                self._teardown_locked()
                raise VDeskError(self.last_error) from exc
            self._last_activity = time.time()
        return self.status()

    def _start_playwright(self) -> None:
        profile = seed_profile(from_live=False)
        w, h = self._width, self._height
        executable = shutil.which("google-chrome-stable") or shutil.which("chromium") or shutil.which("chromium-browser")

        def launch():
            assert self._worker._pw is not None
            kwargs = dict(
                headless=True,
                viewport={"width": w, "height": h},
                args=["--no-first-run", "--no-default-browser-check", "--disable-gpu",
                      "--disable-dev-shm-usage", "--no-sandbox"],
            )
            if executable:
                # Reuse the system Chrome/Chromium: Playwright's bundled browser may
                # not be downloaded, and this keeps the persistent profile identical.
                kwargs["executable_path"] = executable
            self._worker._context = self._worker._pw.chromium.launch_persistent_context(
                str(profile), **kwargs
            )
            pages = self._worker._context.pages
            self._worker._page = pages[0] if pages else self._worker._context.new_page()
            self._worker._page.goto("about:blank")

        self._worker.call(launch, timeout=60)

    def _start_wayland(self) -> None:
        kwin = shutil.which("kwin_wayland")
        chrome = shutil.which("google-chrome-stable") or shutil.which("chromium")
        if not kwin:
            raise VDeskError("kwin_wayland not installed")
        if not chrome:
            raise VDeskError("no Chrome/Chromium binary for the virtual display")
        seed_profile(from_live=False)
        sock = f"harvis-vd-{uuid.uuid4().hex[:8]}"
        VDESK_DIR.mkdir(parents=True, exist_ok=True)
        log_path = VDESK_DIR / f"{sock}.log"
        env = {k: v for k, v in os.environ.items() if k not in ("WAYLAND_DISPLAY", "DISPLAY")}
        env["XDG_RUNTIME_DIR"] = env.get("XDG_RUNTIME_DIR", str(VDESK_DIR))
        log = open(log_path, "ab", buffering=0)
        self._kwin_proc = subprocess.Popen(
            [kwin, "--virtual", "--socket", sock, "--no-lockscreen", "--xwayland"],
            env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        )
        time.sleep(1.5)
        if self._kwin_proc.poll() is not None:
            raise VDeskError(f"kwin_wayland exited (see {log_path})")
        self._socket_name = sock
        self._cdp_port = 9223
        child_env = dict(env)
        child_env["WAYLAND_DISPLAY"] = sock
        child_env["GDK_BACKEND"] = "wayland"
        self._chrome_proc = subprocess.Popen(
            [
                chrome, f"--user-data-dir={PROFILE_DIR}",
                "--ozone-platform=wayland", "--no-first-run", "--no-default-browser-check",
                f"--window-size={self._width},{self._height}",
                f"--remote-debugging-port={self._cdp_port}", "about:blank",
            ],
            env=child_env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
        )
        # Wait for the CDP endpoint, then attach Playwright to it.
        import socket as _socket

        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                with _socket.create_connection(("127.0.0.1", self._cdp_port), timeout=0.5):
                    break
            except OSError:
                time.sleep(0.3)
        else:
            raise VDeskError("virtual Chrome CDP endpoint did not open")

        def attach():
            assert self._worker._pw is not None
            self._worker._browser = self._worker._pw.chromium.connect_over_cdp(
                f"http://127.0.0.1:{self._cdp_port}"
            )
            ctx = self._worker._browser.contexts[0] if self._worker._browser.contexts else self._worker._browser.new_context()
            self._worker._context = ctx
            self._worker._page = ctx.pages[0] if ctx.pages else ctx.new_page()

        self._worker.call(attach, timeout=30)

    def stop(self) -> dict:
        with self._lock:
            self._teardown_locked()
            self._running = False
        return self.status()

    def _teardown_locked(self) -> None:
        self._stop_stream()
        try:
            def close():
                if self._worker._context is not None:
                    try:
                        self._worker._context.close()
                    except Exception:
                        pass
                if self._worker._browser is not None:
                    try:
                        self._worker._browser.close()
                    except Exception:
                        pass
                self._worker._context = None
                self._worker._browser = None
                self._worker._page = None

            self._worker.call(close, timeout=10)
        except Exception:
            pass
        for proc in (self._chrome_proc, self._kwin_proc):
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    pass
        self._chrome_proc = None
        self._kwin_proc = None
        self._socket_name = ""
        self._cdp_port = 0

    def _ensure_running(self) -> None:
        if not self._running:
            self.start(self._backend, self._width, self._height)

    def _page(self):
        self._ensure_running()
        if self._worker._page is None:
            raise VDeskError("no page in the virtual desktop")
        return self._worker._page

    # ── apps / navigation ────────────────────────────────────────────────
    def open_app(self, app: str = "chrome", url: str = "") -> dict:
        app = (app or "chrome").lower()
        if app not in ("chrome", "chromium", "browser"):
            raise VDeskError("only the isolated browser is supported in the virtual desktop")
        self._ensure_running()
        url = url or "about:blank"
        if not url.startswith(("http://", "https://", "about:")):
            url = "https://" + url

        def go():
            self._page().goto(url, timeout=30000, wait_until="domcontentloaded")

        self._worker.call(go, timeout=45)
        self._last_activity = time.time()
        return {"ok": True, "url": url}

    # ── capture ──────────────────────────────────────────────────────────
    def screenshot_jpeg(self, quality: int = 60) -> bytes:
        self._ensure_running()

        def shot():
            return self._page().screenshot(type="jpeg", quality=max(20, min(90, int(quality))))

        data = self._worker.call(shot, timeout=30)
        self._last_activity = time.time()
        return data

    def screenshot_png(self) -> bytes:
        self._ensure_running()
        return self._worker.call(lambda: self._page().screenshot(type="png"), timeout=30)

    def screenshot(self, path: str | None = None) -> dict:
        VDESK_DIR.mkdir(parents=True, exist_ok=True)
        out = Path(path) if path else VDESK_DIR / f"vdesk-{int(time.time())}.png"
        out.write_bytes(self.screenshot_png())
        return {"ok": True, "path": str(out)}

    def record_clip(self, seconds: float = 4.0, fps: int = 10) -> dict:
        seconds = max(1.0, min(30.0, float(seconds)))
        fps = max(4, min(20, int(fps)))
        VDESK_DIR.mkdir(parents=True, exist_ok=True)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise VDeskError("ffmpeg is required for clip recording")
        tmp = Path(tempfile.mkdtemp(prefix="harvis-vdclip-"))
        try:
            n = int(seconds * fps)
            for i in range(n):
                frame = self.screenshot_jpeg(quality=70)
                (tmp / f"f{i:05d}.jpg").write_bytes(frame)
                time.sleep(1.0 / fps)
            out = VDESK_DIR / f"clip-{int(time.time())}.mp4"
            subprocess.run(
                [ffmpeg, "-y", "-framerate", str(fps), "-i", str(tmp / "f%05d.jpg"),
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)],
                capture_output=True, timeout=120,
            )
            if not out.exists():
                raise VDeskError("ffmpeg produced no clip")
            return {"ok": True, "path": str(out), "seconds": seconds}
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # ── input (mode-locked) ──────────────────────────────────────────────
    def input(self, events: list) -> dict:
        if self._mode != "interactive":
            raise VDeskError("read_only mode: viewer input is disabled (Take Control first)")
        if not isinstance(events, list):
            raise VDeskError("events must be a list")
        if len(events) > MAX_EVENTS:
            raise VDeskError("too many events in one batch")
        self._ensure_running()
        for ev in events:
            if not isinstance(ev, dict):
                raise VDeskError("events must be objects")
            self._apply_one(ev)
        self._last_activity = time.time()
        return {"ok": True, "applied": len(events)}

    def _apply_one(self, ev: dict) -> None:
        t = str(ev.get("t", ""))
        page = self._page()
        w, h = self._width, self._height

        def run():
            if t == "mv":
                dx, dy = float(ev.get("dx", 0)), float(ev.get("dy", 0))
                pos = ev.get("_pos") or (w / 2, h / 2)
                page.mouse.move(pos[0] + dx, pos[1] + dy)
            elif t == "abs":
                fx = min(1.0, max(0.0, float(ev.get("fx", 0))))
                fy = min(1.0, max(0.0, float(ev.get("fy", 0))))
                page.mouse.move(fx * w, fy * h)
            elif t == "btn":
                b = str(ev.get("b", "left")).lower()
                if b not in ("left", "right", "middle"):
                    raise ValueError(f"unknown button {b}")
                if ev.get("d", 1) in (1, True, "1", "true"):
                    page.mouse.down(button=b)
                else:
                    page.mouse.up(button=b)
            elif t == "scr":
                page.mouse.wheel(0, -float(ev.get("dy", 0)) * 100)
            elif t == "key":
                page.keyboard.press(str(ev.get("k", "")) or "Enter")
            elif t == "combo":
                parts = [p.strip() for p in str(ev.get("k", "")).split("+") if p.strip()]
                if not parts:
                    raise ValueError("empty key combo")
                page.keyboard.press("+".join(parts))
            elif t == "txt":
                page.keyboard.type(str(ev.get("s", ""))[:2000])
            else:
                raise ValueError(f"unknown event type {t!r}")

        self._worker.call(run, timeout=15)

    # ── streaming ────────────────────────────────────────────────────────
    def _stream_loop(self, fps: int, quality: int) -> None:
        interval = 1.0 / max(1, fps)
        while not self._stream_stop.is_set():
            try:
                with self._cv:
                    viewers = self._viewers
                if viewers == 0 and time.time() - self._last_viewer_left > 5 and time.time() - self._last_activity > IDLE_SLEEP_SECONDS:
                    break
                if viewers == 0:
                    time.sleep(0.3)
                    continue
                frame = self.screenshot_jpeg(quality)
                with self._cv:
                    self._frame = frame
                    self._seq += 1
                    self._cv.notify_all()
            except Exception as exc:  # noqa: BLE001
                LOG.debug("vdesk stream frame failed: %s", exc)
                time.sleep(0.5)
            time.sleep(interval)

    def open_stream(self, width: int = 0, quality: int = 55, fps: int = 10) -> None:
        with self._cv:
            self._viewers += 1
            if self._stream_thread is None or not self._stream_thread.is_alive():
                self._stream_stop = threading.Event()
                self._stream_thread = threading.Thread(
                    target=self._stream_loop, args=(fps, quality), name="harvis-vdesk-stream", daemon=True
                )
                self._stream_thread.start()
        self._last_activity = time.time()

    def close_stream(self) -> None:
        with self._cv:
            self._viewers = max(0, self._viewers - 1)
            self._last_viewer_left = time.time()

    def _stop_stream(self) -> None:
        self._stream_stop.set()
        t = self._stream_thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=2)
        self._stream_thread = None
        with self._cv:
            self._frame = b""
            self._viewers = 0
            self._cv.notify_all()

    def wait_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes]:
        with self._cv:
            if self._seq == last_seq:
                self._cv.wait(timeout)
            return self._seq, self._frame

    # ── status ───────────────────────────────────────────────────────────
    def status(self) -> dict:
        chrome = shutil.which("google-chrome-stable") or shutil.which("chromium")
        with self._cv:
            viewers = self._viewers
            streaming = self._stream_thread is not None and self._stream_thread.is_alive()
        return {
            "ok": self._running,
            "running": self._running,
            "mode": self._mode,
            "backend": self._backend,
            "width": self._width,
            "height": self._height,
            "streaming": streaming,
            "viewers": viewers,
            "chrome": bool(chrome),
            "socket": self._socket_name,
            "profile": str(PROFILE_DIR),
            "error": self.last_error,
        }

    def shutdown(self) -> None:
        try:
            self.stop()
        finally:
            self._worker.shutdown()


_instance: VirtualDesktop | None = None
_instance_lock = threading.Lock()


def get_vdesk() -> VirtualDesktop:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = VirtualDesktop()
        return _instance
