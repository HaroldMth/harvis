"""Live remote desktop for HARVIS Mobile (Wayland desktop portals).

One xdg-desktop-portal RemoteDesktop + ScreenCast session, opened on demand and
closed again after a period of inactivity:

  * input  relative pointer motion, absolute pointer, buttons, smooth scroll and
           keysyms sent straight into the open session (no process spawn per
           event, unlike the ``wayland-computer`` CLI).
  * video  the portal's PipeWire stream -> GStreamer -> JPEG frames. The
           companion serves them to the phone as MJPEG.

It uses the standard xdg-desktop-portal RemoteDesktop and ScreenCast
interfaces. This works with portal backends such as KDE Plasma and GNOME.
The portal restore token is reused when available; the desktop may ask the
user to approve a new or expired session.

Dependencies (all already used by HARVIS): ``dbus-fast``, ``wayland-computer-use``,
PyGObject with GStreamer (``gst-plugin-pipewire`` + ``gst-plugins-good``).

The module imports nothing heavy at import time so tests and machines without a
desktop can still import ``brain.mobile_companion``.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import threading
import time
import uuid
from typing import Any

LOG = logging.getLogger("harvis.remote")

CONNECT_TIMEOUT = 150.0        # first use may wait for the desktop consent dialog
BATCH_TIMEOUT = 8.0
IDLE_CLOSE_SECONDS = 90.0      # close the portal session after this much inactivity
STREAM_LINGER_SECONDS = 20.0   # keep the pipeline briefly after the last viewer leaves
MAX_EVENTS_PER_BATCH = 200


def _desktop_session_info() -> tuple[str, str]:
    """Return a friendly desktop and session type for diagnostics/status."""
    try:
        from tools.session import graphical_env
        env = graphical_env()
    except Exception:  # noqa: BLE001 - environment-only fallback for minimal installs
        env = os.environ
    desktops = env.get("XDG_CURRENT_DESKTOP", "").replace(":", ";").split(";")
    desktop = next((item.strip() for item in desktops if item.strip()), "unknown")
    session = env.get("XDG_SESSION_TYPE", "").strip().lower() or "unknown"
    return desktop, session


def _restore_token_path():
    """Use the established token location without requiring a KDE-specific tool.

    Keep the wayland-computer-use location so existing HARVIS installs retain
    their approved portal session when upgrading.
    """
    from pathlib import Path

    configured = os.environ.get("HARVIS_PORTAL_RESTORE_TOKEN", "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".wayland-computer-use" / "portal-restore-token"


class RemoteDesktopError(RuntimeError):
    """Remote desktop is unavailable or the session failed."""


class RemoteDesktop:
    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._aio_lock: asyncio.Lock | None = None

        # portal session (touched only from the loop thread)
        self._bus: Any = None
        self._rd: Any = None
        self._sc: Any = None
        self._session: str | None = None
        self._node_id: int | None = None
        self._stream_size: tuple[int, int] | None = None
        self._connected = False
        self.last_error = ""
        self._last_activity = time.time()

        # video
        self._cv = threading.Condition()
        self._frame = b""
        self._seq = 0
        self._viewers = 0
        self._last_viewer_left = 0.0
        self._pl_lock = threading.Lock()
        self._pipeline: Any = None
        self._pump_thread: threading.Thread | None = None
        self._pump_stop = threading.Event()
        self._stream_spec: tuple[int, int, int] | None = None

    # ── event loop plumbing ────────────────────────────────────────────────
    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._start_lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(target=self._run_loop, args=(loop,), name="harvis-remote-portal", daemon=True)
                thread.start()
                self._loop = loop
                self._thread = thread
                asyncio.run_coroutine_threadsafe(self._reaper(), loop)
            return self._loop

    @staticmethod
    def _run_loop(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        loop.run_forever()

    def _call(self, coro: Any, timeout: float) -> Any:
        loop = self._ensure_loop()
        fut = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return fut.result(timeout)
        except concurrent.futures.TimeoutError as exc:
            fut.cancel()
            desktop, _ = _desktop_session_info()
            raise RemoteDesktopError(
                f"remote desktop timed out on {desktop} (is the screen sharing consent dialog waiting?)"
            ) from exc

    # ── portal session ─────────────────────────────────────────────────────
    async def _request(self, call: Any, *args: Any, options: dict) -> dict:
        """Call a portal method and wait for its Request object's Response."""
        from dbus_fast import Variant
        from dbus_fast.constants import MessageType

        token = f"harvis{uuid.uuid4().hex[:12]}"
        options = dict(options)
        options["handle_token"] = Variant("s", token)
        sender = self._bus.unique_name[1:].replace(".", "_")
        request_path = f"/org/freedesktop/portal/desktop/request/{sender}/{token}"
        fut = asyncio.get_running_loop().create_future()

        def handler(msg: Any) -> None:
            if (
                msg.message_type == MessageType.SIGNAL
                and msg.path == request_path
                and msg.member == "Response"
                and not fut.done()
            ):
                code, results = msg.body
                fut.set_result((code, results))

        self._bus.add_message_handler(handler)
        try:
            await call(*args, options)
            code, results = await asyncio.wait_for(fut, timeout=120)
        finally:
            self._bus.remove_message_handler(handler)
        if code != 0:
            raise RemoteDesktopError(f"portal refused (code {code}): permission not granted?")
        return results

    async def _ensure_connected(self) -> None:
        if self._connected:
            return
        if self._aio_lock is None:
            self._aio_lock = asyncio.Lock()
        async with self._aio_lock:
            if self._connected:
                return
            try:
                await self._connect()
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc) or exc.__class__.__name__
                LOG.warning("remote desktop connect failed: %s", self.last_error)
                await self._teardown()
                if isinstance(exc, RemoteDesktopError):
                    raise
                raise RemoteDesktopError(self.last_error) from exc
            self.last_error = ""

    async def _connect(self) -> None:
        try:
            from dbus_fast import Variant
            from dbus_fast.aio import MessageBus
            from wayland_computer_use import core as wcu
        except ImportError as exc:
            raise RemoteDesktopError(f"missing dependency: {exc}") from exc
        import fcntl

        self._wcu = wcu
        token_file = _restore_token_path()
        # restore_token is single-use; share the CLI's lock so we never race it
        lock_path = token_file.with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        await asyncio.to_thread(fcntl.flock, lock_fd, fcntl.LOCK_EX)
        try:
            self._bus = await MessageBus(negotiate_unix_fd=True).connect()
            intro = await self._bus.introspect("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
            proxy = self._bus.get_proxy_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop", intro)
            self._rd = proxy.get_interface("org.freedesktop.portal.RemoteDesktop")
            self._sc = proxy.get_interface("org.freedesktop.portal.ScreenCast")

            results = await self._request(
                self._rd.call_create_session,
                options={"session_handle_token": Variant("s", f"harvisrd{uuid.uuid4().hex[:8]}")},
            )
            self._session = results["session_handle"].value

            select_opts = {"types": Variant("u", 3), "persist_mode": Variant("u", 2)}
            if token_file.exists():
                select_opts["restore_token"] = Variant("s", token_file.read_text().strip())
            await self._request(self._rd.call_select_devices, self._session, options=select_opts)
            # cursor_mode 2 = embedded: the pointer is drawn into the video
            await self._request(
                self._sc.call_select_sources,
                self._session,
                options={"types": Variant("u", 1), "cursor_mode": Variant("u", 2)},
            )
            results = await self._request(self._rd.call_start, self._session, "", options={})

            token = results.get("restore_token")
            if token is not None:
                token_file.parent.mkdir(exist_ok=True)
                os.chmod(token_file.parent, 0o700)
                fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as f:
                    f.write(token.value)
                os.chmod(token_file, 0o600)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        streams = results.get("streams")
        if streams is None or not streams.value:
            raise RemoteDesktopError("the portal returned no screen stream")
        first = streams.value[0]
        self._node_id = int(first[0])
        self._stream_size = None
        try:
            props = first[1]
            size = props.get("size")
            if size is not None:
                sv = size.value if hasattr(size, "value") else size
                self._stream_size = (int(sv[0]), int(sv[1]))
        except Exception:  # noqa: BLE001 - size is optional
            self._stream_size = None
        self._connected = True
        self._last_activity = time.time()
        LOG.info("remote desktop connected (node %s, size %s)", self._node_id, self._stream_size)

    async def _teardown(self) -> None:
        self._connected = False
        self._stop_pipeline()
        session, bus = self._session, self._bus
        self._session = self._bus = self._rd = self._sc = None
        self._node_id = None
        if bus is not None and session:
            try:
                from dbus_fast import Message

                await asyncio.wait_for(
                    bus.call(
                        Message(
                            destination="org.freedesktop.portal.Desktop",
                            path=session,
                            interface="org.freedesktop.portal.Session",
                            member="Close",
                        )
                    ),
                    timeout=3,
                )
            except Exception:  # noqa: BLE001
                pass
        if bus is not None:
            try:
                bus.disconnect()
            except Exception:  # noqa: BLE001
                pass

    async def _reaper(self) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                now = time.time()
                with self._cv:
                    viewers = self._viewers
                    left = self._last_viewer_left
                if viewers == 0 and self._pipeline is not None and now - left > STREAM_LINGER_SECONDS:
                    self._stop_pipeline()
                if viewers == 0 and self._connected and now - self._last_activity > IDLE_CLOSE_SECONDS:
                    LOG.info("remote desktop idle, closing portal session")
                    await self._teardown()
            except Exception:  # noqa: BLE001
                LOG.exception("remote reaper failed")

    # ── input ──────────────────────────────────────────────────────────────
    def _keysym(self, name: str) -> int:
        n = str(name)
        low = n.lower()
        if low in self._wcu.KEYSYM:
            return self._wcu.KEYSYM[low]
        if len(n) == 1:
            return self._wcu.char_keysym(n)
        raise ValueError(f"unknown key: {name}")

    async def _apply(self, ev: dict) -> None:
        t = str(ev.get("t", ""))
        rd, session = self._rd, self._session
        if t == "mv":
            dx, dy = float(ev.get("dx", 0)), float(ev.get("dy", 0))
            if dx or dy:
                await rd.call_notify_pointer_motion(session, {}, dx, dy)
        elif t == "abs":
            size = self._stream_size
            if not size or self._node_id is None:
                raise ValueError("screen size unknown; use relative mode")
            fx = min(1.0, max(0.0, float(ev.get("fx", 0))))
            fy = min(1.0, max(0.0, float(ev.get("fy", 0))))
            await rd.call_notify_pointer_motion_absolute(session, {}, self._node_id, fx * size[0], fy * size[1])
        elif t == "btn":
            name = str(ev.get("b", "left")).lower()
            if name not in self._wcu.BTN:
                raise ValueError(f"unknown button: {name}")
            down = 1 if ev.get("d", 1) in (1, True, "1", "true") else 0
            await rd.call_notify_pointer_button(session, {}, self._wcu.BTN[name], down)
        elif t == "scr":
            dx, dy = float(ev.get("dx", 0)), float(ev.get("dy", 0))
            if dx or dy:
                await rd.call_notify_pointer_axis(session, {}, dx, dy)
        elif t == "key":
            down = 1 if ev.get("d", 1) in (1, True, "1", "true") else 0
            await rd.call_notify_keyboard_keysym(session, {}, self._keysym(ev.get("k", "")), down)
        elif t == "txt":
            for ch in str(ev.get("s", ""))[:2000]:
                if ch == "\n":
                    sym = self._wcu.KEYSYM["enter"]
                elif ch == "\t":
                    sym = self._wcu.KEYSYM["tab"]
                else:
                    sym = self._wcu.char_keysym(ch)
                await rd.call_notify_keyboard_keysym(session, {}, sym, 1)
                await rd.call_notify_keyboard_keysym(session, {}, sym, 0)
        elif t == "combo":
            parts = [p.strip() for p in str(ev.get("k", "")).split("+") if p.strip()]
            if not parts:
                raise ValueError("empty key combo")
            syms = [self._keysym(p) for p in parts]
            for sym in syms:
                await rd.call_notify_keyboard_keysym(session, {}, sym, 1)
            await asyncio.sleep(0.01)
            for sym in reversed(syms):
                await rd.call_notify_keyboard_keysym(session, {}, sym, 0)
        else:
            raise ValueError(f"unknown event type: {t!r}")

    async def _run_batch(self, events: list) -> None:
        await self._ensure_connected()
        self._last_activity = time.time()
        try:
            for ev in events:
                if not isinstance(ev, dict):
                    raise ValueError("events must be objects")
                await self._apply(ev)
        except (ValueError, KeyError, TypeError):
            raise
        except Exception as exc:  # noqa: BLE001 - the session probably died (suspend, portal restart)
            self.last_error = f"input failed: {exc}"
            LOG.warning("remote input failed, dropping session: %s", exc)
            await self._teardown()
            raise RemoteDesktopError(self.last_error) from exc

    def run_batch(self, events: list) -> None:
        """Apply input events in order. Raises ValueError for bad events."""
        if not isinstance(events, list):
            raise ValueError("events must be a list")
        if len(events) > MAX_EVENTS_PER_BATCH:
            raise ValueError("too many events in one batch")
        timeout = BATCH_TIMEOUT if self._connected else CONNECT_TIMEOUT
        self._call(self._run_batch(events), timeout)

    # ── video ──────────────────────────────────────────────────────────────
    async def _open_fd(self) -> int:
        return int(await self._sc.call_open_pipe_wire_remote(self._session, {}))

    async def _start_stream(self, width: int, quality: int, fps: int) -> None:
        await self._ensure_connected()
        self._last_activity = time.time()
        spec = (int(width), int(quality), int(fps))
        restart = False
        with self._pl_lock:
            if self._pipeline is not None:
                if self._stream_spec == spec:
                    return
                # Settings changed (e.g. the phone switched quality preset).
                # Restart so the new resolution/fps actually takes effect.
                restart = True
        if restart:
            self._stop_pipeline()
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
        except Exception as exc:  # noqa: BLE001
            raise RemoteDesktopError(f"GStreamer (PyGObject) unavailable: {exc}") from exc
        Gst.init(None)
        if Gst.ElementFactory.find("pipewiresrc") is None:
            raise RemoteDesktopError("GStreamer pipewiresrc missing (install gst-plugin-pipewire)")
        if Gst.ElementFactory.find("jpegenc") is None:
            raise RemoteDesktopError("GStreamer jpegenc missing (install gst-plugins-good)")

        attempts = [(True, True), (True, False), (False, False)]  # (videorate, keepalive)
        last_err = "pipeline failed to start"
        for use_rate, keepalive in attempts:
            fd = await self._open_fd()
            # pipewiresrc reports an unknown framerate (0/1) in its caps, so
            # videorate's max-rate alone does not always drop frames. Add an
            # explicit output caps filter to make the cap stick.
            rate = (
                f"videorate drop-only=true max-rate={fps} ! video/x-raw,framerate={fps}/1 ! "
                if use_rate
                else ""
            )
            ka = " keepalive-time=500" if keepalive else ""
            desc = (
                f"pipewiresrc fd={fd} path={self._node_id} do-timestamp=true{ka} ! {rate}"
                # Scale first, so colour conversion runs on the small picture.
                f"videoscale n-threads=4 ! video/x-raw,width={width} ! videoconvert n-threads=4 ! "
                f"jpegenc quality={quality} ! appsink name=sink max-buffers=1 drop=true sync=false"
            )
            try:
                pipeline = Gst.parse_launch(desc)
            except Exception as exc:  # noqa: BLE001
                last_err = f"parse: {exc}"
                try:
                    os.close(fd)
                except OSError:
                    pass
                continue
            ret = pipeline.set_state(Gst.State.PLAYING)
            if ret == Gst.StateChangeReturn.FAILURE:
                pipeline.set_state(Gst.State.NULL)
                last_err = "pipeline refused to start"
                continue
            bus = pipeline.get_bus()
            err = bus.timed_pop_filtered(300 * Gst.MSECOND, Gst.MessageType.ERROR)
            if err is not None:
                gerr, dbg = err.parse_error()
                pipeline.set_state(Gst.State.NULL)
                last_err = f"{gerr.message} ({dbg})"
                continue
            sink = pipeline.get_by_name("sink")
            stop = threading.Event()
            thread = threading.Thread(
                target=self._pump, args=(Gst, sink, stop, int(fps)), name="harvis-remote-pump", daemon=True
            )
            with self._pl_lock:
                self._pipeline = pipeline
                self._pump_stop = stop
                self._pump_thread = thread
                self._stream_spec = spec
            thread.start()
            LOG.info("remote stream started (width=%s quality=%s fps=%s rate=%s keepalive=%s)", width, quality, fps, use_rate, keepalive)
            return
        raise RemoteDesktopError(f"could not start screen capture: {last_err}")

    def _pump(self, Gst: Any, sink: Any, stop: threading.Event, fps: int = 15) -> None:
        # Hard ceiling on what we hand to MJPEG viewers. Even if GStreamer's
        # videorate lets extra frames through, never publish more than fps/s;
        # otherwise the phone is flooded (~5 MB/s at 60fps) and input feels
        # delayed while Wi-Fi and JPEG decoding are saturated.
        min_interval = 1.0 / max(1, int(fps))
        # Allow a little scheduling jitter so a pipeline already running at the
        # requested rate does not lose every other frame just because it
        # arrives a millisecond early.
        tolerance = min(0.010, min_interval * 0.25)
        next_emit = 0.0
        while not stop.is_set():
            try:
                sample = sink.emit("try-pull-sample", 100 * Gst.MSECOND)
            except Exception:  # noqa: BLE001
                break
            if sample is None:
                continue
            now = time.monotonic()
            if now + tolerance < next_emit:
                continue
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue
            try:
                data = bytes(info.data)
            finally:
                buf.unmap(info)
            with self._cv:
                self._frame = data
                self._seq += 1
                self._cv.notify_all()
            next_emit = now + min_interval

    def _stop_pipeline(self) -> None:
        with self._pl_lock:
            pipeline, thread, stop = self._pipeline, self._pump_thread, self._pump_stop
            self._pipeline = None
            self._pump_thread = None
            self._stream_spec = None
        if pipeline is None:
            return
        stop.set()
        try:
            from gi.repository import Gst

            pipeline.set_state(Gst.State.NULL)
        except Exception:  # noqa: BLE001
            pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        with self._cv:
            self._frame = b""
            self._cv.notify_all()

    def open_stream(self, width: int = 1280, quality: int = 55, fps: int = 15) -> None:
        with self._cv:
            self._viewers += 1
        try:
            self._call(self._start_stream(int(width), int(quality), int(fps)), CONNECT_TIMEOUT)
        except BaseException:
            self.close_stream()
            raise

    def close_stream(self) -> None:
        with self._cv:
            self._viewers = max(0, self._viewers - 1)
            self._last_viewer_left = time.time()

    def wait_frame(self, last_seq: int, timeout: float = 2.0) -> tuple[int, bytes]:
        """Block until a frame newer than ``last_seq`` exists (or timeout)."""
        with self._cv:
            if self._seq == last_seq:
                self._cv.wait(timeout)
            return self._seq, self._frame

    # ── misc ───────────────────────────────────────────────────────────────
    def status(self) -> dict:
        deps_ok = True
        missing = ""
        try:
            import dbus_fast  # noqa: F401
            import wayland_computer_use  # noqa: F401
        except ImportError as exc:
            deps_ok, missing = False, str(exc)
        with self._cv:
            viewers = self._viewers
        size = self._stream_size
        desktop, session_type = _desktop_session_info()
        return {
            "available": deps_ok,
            "desktop": desktop,
            "session_type": session_type,
            "connected": self._connected,
            "streaming": self._pipeline is not None,
            "viewers": viewers,
            "width": size[0] if size else 0,
            "height": size[1] if size else 0,
            "error": missing or self.last_error,
        }

    def shutdown(self) -> None:
        loop = self._loop
        if loop is None:
            return
        try:
            self._call(self._teardown(), 5)
        except RemoteDesktopError:
            pass


_instance: RemoteDesktop | None = None
_instance_lock = threading.Lock()


def get_remote() -> RemoteDesktop:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = RemoteDesktop()
        return _instance
