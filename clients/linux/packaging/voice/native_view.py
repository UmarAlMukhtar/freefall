"""Read fresh local foreground JPEGs through the native review session."""

from __future__ import annotations

from collections.abc import Callable
import json
import math
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import selectors
import stat
import subprocess
import sys
import threading
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from gestures import FreshFrameUnavailable, Target, _monitor_snapshot, _read, _rect, _window_snapshot  # noqa: E402


MAX_JPEG = 8 * 1024 * 1024
MAX_HEADER = 1024
MAX_FRAMES = 8
START_TIMEOUT = 44.0
FRAME_TIMEOUT = 5.0
MAX_LIFETIME = 130.0
POLL = 0.02
REPAINT_WAIT = 0.14
REPAINT_SIZE = 6
REPAINT_CLEARANCE = 12
REPAINT_LIFETIME_MS = 1800
REPAINT_REQUEST = "--repaint-transparent"
STOP_ID = re.compile(r"[a-f0-9]{32}")
STOP_PROMPT = re.compile(
    rb"Your desktop did not say which keys stop Freefall\. Press your stop shortcut once now to confirm it "
    rb"\(waiting (\d{1,2}) s\)\. On Hyprland, bind keys to the global shortcut [^\s:]+:freefall-stop\."
)
STOPPED = b"Freefall input interrupted"
NO_FRESH_FRAME = "No fresh frame arrived from the selected monitor."
ERRORS = (
    (b"voice screen grant", "Remember screen access in Freefall settings first."),
    (b"Remember screen access", "Remember screen access in Freefall settings first."),
    (b"screen access was disabled", "Voice screen sharing was disabled."),
    (b"screen sharing is disabled", "Voice screen sharing was disabled."),
    (b"enabled voice screen access", "Remember screen access and configure the Freefall stop shortcut first."),
    (b"stop shortcut was not pressed", "The Freefall stop shortcut was not confirmed."),
    (b"voice stop monitor", "The Freefall stop shortcut is unavailable."),
    (b"portal cannot restore", "The desktop portal could not restore screen access."),
    (b"foreground view changed", "The foreground changed or part of it could not be captured safely."),
    (b"foreground geometry changed", "The foreground geometry changed."),
    (b"No new pixels", NO_FRESH_FRAME),
)


def _client() -> str:
    default_root = Path.home() / ".local/opt/freefall"
    root = Path(os.environ.get("FREEFALL_ROOT") or default_root)
    path = Path(os.environ.get("FREEFALL_CLIENT") or root / "bin/freefall-linux")
    reason = "The native Freefall review client is unavailable."
    try:
        if not path.is_absolute():
            raise ValueError(reason)
        real = path.resolve(strict=True)
        entry = real.stat()
        if (
            not stat.S_ISREG(entry.st_mode)
            or entry.st_uid not in (0, os.getuid())
            or entry.st_mode & 0o022
            or not os.access(real, os.X_OK)
        ):
            raise ValueError(reason)
        return str(real)
    except OSError as exc:
        raise ValueError(reason) from exc


def _overlaps(a, b):
    x, y, w, h = a
    left, top, width, height = b
    return x < left + width and left < x + w and y < top + height and top < y + h


def _clear_corner(target, monitor, clients, layers):
    """Require clear monitor space beyond the active crop and mapped windows."""
    x, y, width, height = target.monitor_rect
    gutter = REPAINT_SIZE + REPAINT_CLEARANCE
    if min(width, height) < 2 * gutter:
        return None
    reserved = monitor["reserved"]
    if (
        not isinstance(reserved, list)
        or len(reserved) != 4
        or any(type(value) is not int or value < 0 for value in reserved)
    ):
        return None
    left, top, right, bottom = reserved
    if left + right >= width - gutter or top + bottom >= height - gutter:
        return None
    if not isinstance(clients, list) or len(clients) > 512:
        return None
    obstacles = [target.rect]
    for client in clients:
        if client.get("mapped") is not True or client.get("hidden") is True:
            continue
        workspace = client.get("workspace", {}).get("id")
        if type(workspace) is int and workspace != target.workspace and client.get("pinned") is not True:
            continue
        obstacles.append(_rect(*client["at"], *client["size"]))
    levels = layers[target.monitor]["levels"]
    if levels.keys() != {"0", "1", "2", "3"}:
        return None
    # Ignore the wallpaper level. Reject a panel or other UI in the gutter.
    # Check both coordinate origins because layer reports vary by Hyprland version.
    for level in ("1", "2", "3"):
        surfaces = levels[level]
        if not isinstance(surfaces, list) or len(surfaces) > 128:
            return None
        for region in surfaces:
            rect = _rect(*(region[key] for key in ("x", "y", "w", "h")))
            obstacles.extend((rect, (rect[0] + x, rect[1] + y, *rect[2:])))
    for at_right, at_bottom in ((True, True), (False, True), (True, False), (False, False)):
        if (right if at_right else left) or (bottom if at_bottom else top):
            continue
        corner = (x + width - gutter if at_right else x, y + height - gutter if at_bottom else y, gutter, gutter)
        if not any(_overlaps(corner, rect) for rect in obstacles):
            return at_right, at_bottom
    return None


def _repaint_target(request):
    if not isinstance(request, list) or len(request) != 8:
        return None
    pid, address, monitor_id, monitor, crop, monitor_rect, workspace, scale = request
    if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(scale):
        return None
    first = _read("activewindow")
    snapshot = _window_snapshot(first)
    if snapshot != (pid, address, snapshot[2], snapshot[3], workspace, tuple(crop), monitor_id):
        return None
    if first.get("fullscreen") != 0 or first.get("fullscreenClient", 0) != 0:
        return None
    monitors = _read("monitors")
    if _monitor_snapshot(monitors, monitor_id, workspace) != (monitor, tuple(monitor_rect), scale, 0):
        return None
    target = Target(
        *snapshot,
        monitor,
        tuple(monitor_rect),
        scale,
        0,
        (0, 0),
        time.monotonic(),
        os.environ["HYPRLAND_INSTANCE_SIGNATURE"] + "\0" + os.environ["WAYLAND_DISPLAY"],
    )
    selected = next(item for item in monitors if item["id"] == monitor_id)
    corner = _clear_corner(target, selected, _read("clients"), _read("layers"))
    if corner is None:
        return None
    second = _read("activewindow")
    if (
        _window_snapshot(second) != snapshot
        or second.get("fullscreen") != 0
        or second.get("fullscreenClient", 0) != 0
        or _monitor_snapshot(_read("monitors"), monitor_id, workspace) != (monitor, tuple(monitor_rect), scale, 0)
    ):
        return None
    return target, corner


def _run_repaint() -> None:
    """Run a short, private GTK loop for one already-authorized frame wait."""
    if (
        not STOP_ID.fullmatch(os.environ.get("FREEFALL_VOICE_STOP_ID", ""))
        or os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local"
        or not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        or not os.environ.get("WAYLAND_DISPLAY")
    ):
        return
    from freefall_voice import SessionLockCheck, voice_screen_requested

    locked = SessionLockCheck()
    if not voice_screen_requested() or locked(immediate=True):
        return
    line = sys.stdin.buffer.readline(MAX_HEADER + 1)
    if len(line) > MAX_HEADER or not line.endswith(b"\n"):
        return
    request = json.loads(line)

    import cairo
    import gi

    gi.require_version("Gdk", "3.0")
    gi.require_version("Gtk", "3.0")
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import Gdk, GLib, Gtk, GtkLayerShell

    display = Gdk.Display.get_default()
    if display is None or "wayland" not in display.__gtype__.name.casefold() or not GtkLayerShell.is_supported():
        return
    located = _repaint_target(request)
    if located is None:
        return
    target, (at_right, at_bottom) = located
    mx, my, mw, mh = target.monitor_rect
    monitor = display.get_monitor_at_point(mx + mw // 2, my + mh // 2)
    if monitor is None:
        return
    bounds = monitor.get_geometry()
    if (bounds.x, bounds.y, bounds.width, bounds.height) != target.monitor_rect:
        return
    visual = display.get_default_screen().get_rgba_visual()
    if visual is None:
        return
    loop = GLib.MainLoop()
    window = Gtk.Window()

    def shape(widget, *_):
        native = widget.get_window()
        native.input_shape_combine_region(cairo.Region(cairo.RectangleInt(-2, -2, 1, 1)), 0, 0)
        native.set_opaque_region(cairo.Region())
        return False

    def draw(_, cr):
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        return True

    def stop(*_):
        loop.quit()
        return GLib.SOURCE_REMOVE

    def repaint():
        if not voice_screen_requested() or locked():
            return stop()
        window.queue_draw_area(0, 0, REPAINT_SIZE, REPAINT_SIZE)
        return GLib.SOURCE_CONTINUE

    try:
        window.set_app_paintable(True)
        window.set_decorated(False)
        window.set_accept_focus(False)
        window.set_focus_on_map(False)
        window.set_resizable(False)
        window.set_visual(visual)
        window.set_size_request(REPAINT_SIZE, REPAINT_SIZE)
        window.set_default_size(REPAINT_SIZE, REPAINT_SIZE)
        shell = GtkLayerShell
        shell.init_for_window(window)
        shell.set_monitor(window, monitor)
        shell.set_namespace(window, "freefall-transparent-repaint")
        shell.set_layer(window, shell.Layer.TOP)
        shell.set_keyboard_mode(window, shell.KeyboardMode.NONE)
        shell.set_exclusive_zone(window, -1)
        shell.set_anchor(window, shell.Edge.RIGHT if at_right else shell.Edge.LEFT, True)
        shell.set_anchor(window, shell.Edge.BOTTOM if at_bottom else shell.Edge.TOP, True)
        window.connect("realize", shape)
        window.connect("map-event", shape)
        window.connect("draw", draw)
        GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT, GLib.IO_HUP | GLib.IO_ERR | GLib.IO_IN, stop)
        GLib.timeout_add(REPAINT_LIFETIME_MS, stop)
        GLib.timeout_add(45, repaint)
        with selectors.DefaultSelector() as status:
            status.register(sys.stdin.fileno(), selectors.EVENT_READ)
            if status.select(0) or locked(immediate=True) or not voice_screen_requested():
                return
        window.show()
        loop.run()
    finally:
        window.destroy()
        display.flush()


class View:
    def __init__(self, target: Target, report: Callable[[str, str, str], None]):
        if not isinstance(target, Target):
            raise ValueError("No valid reviewed foreground target was provided.")
        self.target = target
        self.report = report
        self._process: subprocess.Popen | None = None
        self._stderr: threading.Thread | None = None
        self._selector: selectors.BaseSelector | None = None
        self._stop = threading.Event()
        self._diagnostics_ended = threading.Event()
        self._status: Queue[tuple[str, str]] = Queue(maxsize=5)
        self._last_error: str | None = None
        self._buffer = bytearray()
        self._deadline = 0.0
        self._last_seq = -1
        self._frame_count = 0
        self._closed = False
        self._ready = False
        self._frame_wait: float | None = None
        self._repaint_process: subprocess.Popen | None = None

    def __enter__(self) -> View:
        if self._closed or self._process is not None:
            raise ValueError("The reviewed view session is no longer available.")
        if os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local":
            raise ValueError("Reviewed screen control requires local Freefall processing.")
        if not STOP_ID.fullmatch(os.environ.get("FREEFALL_VOICE_STOP_ID", "")):
            raise ValueError("The Freefall stop shortcut is unavailable.")
        if os.environ.get("FREEFALL_NO_RESTORE_TOKEN", "").strip().lower() in {"true", "1"}:
            raise ValueError("Voice screen sharing is disabled.")
        argv = [_client(), "--review-view", f"pid:{self.target.pid}", self.target.address]
        env = dict(os.environ, FREEFALL_VOICE_PORTAL="1")
        try:
            self._process = subprocess.Popen(
                argv,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
            )
            self._deadline = time.monotonic() + MAX_LIFETIME
            self._selector = selectors.DefaultSelector()
            self._selector.register(self._process.stdout, selectors.EVENT_READ)
            self._stderr = threading.Thread(
                target=self._drain_stderr,
                args=(self._process.stderr,),
                name="freefall-review-stderr",
                daemon=True,
            )
            self._stderr.start()
            if self._line(time.monotonic() + START_TIMEOUT) != b"ready":
                raise ValueError("The native Freefall review client returned an invalid response.")
            self._ready = True
            self._report_status()
            self._raise_if_stopped()
            return self
        except BaseException as exc:
            self.close()
            if isinstance(exc, OSError) and not isinstance(exc, InterruptedError):
                raise ValueError("The native Freefall review client could not start.") from exc
            raise

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def close(self):
        self._closed = True
        self._ready = False
        self._finish_repaint()
        if self._selector is not None:
            self._selector.close()
            self._selector = None
        if (process := self._process) is None:
            return
        # EOF lets the Rust client close the portal cleanly when idle.
        process.stdin.close()
        try:
            process.wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=0.4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        process.stdout.close()
        if self._stderr is not None and self._stderr.ident is not None:
            self._stderr.join(timeout=0.2)
        process.stderr.close()
        self._process = None
        self._buffer.clear()

    def cancelled(self) -> bool:
        """Observe local cancellation, readiness or native capability loss."""
        process = self._process
        return (
            self._closed
            or not self._ready
            or self._stop.is_set()
            or self._diagnostics_ended.is_set()
            or process is None
            or process.poll() is not None
            or time.monotonic() >= self._deadline
        )

    def _start_repaint_if_waiting(self):
        waiting = self._frame_wait
        if waiting is None or time.monotonic() - waiting < REPAINT_WAIT:
            return
        self._frame_wait = None
        target = self.target
        # The process only starts on a stalled request in the already
        # authorized view. Fresh crop validation stays in the native client.
        if self.cancelled() or target.session != os.environ.get(
            "HYPRLAND_INSTANCE_SIGNATURE", ""
        ) + "\0" + os.environ.get("WAYLAND_DISPLAY", ""):
            return
        request = [
            target.pid,
            target.address,
            target.monitor_id,
            target.monitor,
            target.rect,
            target.monitor_rect,
            target.workspace,
            target.scale,
        ]
        try:
            self._repaint_process = subprocess.Popen(
                [sys.executable, "-I", str(Path(__file__).resolve()), REPAINT_REQUEST],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
            self._repaint_process.stdin.write((json.dumps(request) + "\n").encode())
        except (OSError, RuntimeError, ValueError):
            self._finish_repaint()

    def _finish_repaint(self):
        self._frame_wait = None
        if (process := self._repaint_process) is None:
            return
        self._repaint_process = None
        try:
            process.stdin.close()
        except OSError:
            pass
        try:
            try:
                process.wait(timeout=0.08)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=0.12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=0.1)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def _note(self, line: bytes):
        if line == STOPPED:
            self._stop.set()
            return
        status = None
        if match := STOP_PROMPT.fullmatch(line):
            seconds = int(match[1])
            if 1 <= seconds <= 60:
                status = (
                    "Confirm your stop shortcut",
                    f"Press your configured Freefall stop shortcut once within {seconds} seconds.",
                )
        elif line == b"stop shortcut confirmed":
            status = ("Stop shortcut ready", "Press it again at any time to stop.")
        elif line == b"Freefall voice screen: restoring":
            status = ("Preparing your view", "Using the monitor you approved in Freefall settings.")
        else:
            for diagnostic, message in ERRORS:
                if diagnostic.lower() in line.lower():
                    self._last_error = message
                    break
        if status is not None:
            try:
                self._status.put_nowait(status)
            except Full:
                pass

    def _drain_stderr(self, stream):
        # Discard overlong or unknown diagnostics. Never forward raw native output.
        line = bytearray()
        overflow = False
        try:
            while data := os.read(stream.fileno(), 4096):
                for byte in data:
                    if byte == 10:
                        if not overflow:
                            self._note(bytes(line))
                        line.clear()
                        overflow = False
                    elif not overflow:
                        if len(line) < MAX_HEADER:
                            line.append(byte)
                        else:
                            overflow = True
            if line and not overflow:
                self._note(bytes(line))
        except OSError:
            pass
        finally:
            self._diagnostics_ended.set()

    def _report_status(self):
        # Always call report from the owner thread to serialize JSON output.
        while True:
            try:
                title, detail = self._status.get_nowait()
            except Empty:
                return
            self.report("status", title, detail)

    def _raise_if_stopped(self):
        if self._stop.is_set() or self._closed:
            raise InterruptedError("Reviewed screen control was stopped.")

    def _lost_screen(self):
        self._diagnostics_ended.wait(0.05)
        self._report_status()
        self._raise_if_stopped()
        message = self._last_error or "The native client could not provide a fresh view of the approved screen."
        if message == NO_FRESH_FRAME:
            raise FreshFrameUnavailable(message)
        raise ValueError(message)

    def _read(self, count: int, deadline: float) -> bytes:
        deadline = min(deadline, self._deadline)
        assert self._selector is not None and self._process is not None
        while True:
            self._report_status()
            self._raise_if_stopped()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("Timed out waiting for a fresh view of the approved screen.")
            if self._selector.select(min(POLL, remaining)):
                try:
                    data = os.read(self._process.stdout.fileno(), count)
                except OSError:
                    self._lost_screen()
                if not data:
                    self._lost_screen()
                self._raise_if_stopped()
                self._frame_wait = None
                return data
            if self._process.poll() is not None or self._diagnostics_ended.is_set():
                self._lost_screen()
            self._start_repaint_if_waiting()

    def _line(self, deadline: float) -> bytes:
        while b"\n" not in self._buffer:
            if len(self._buffer) >= MAX_HEADER:
                raise ValueError("The native Freefall review client returned an invalid header.")
            self._buffer.extend(self._read(MAX_HEADER - len(self._buffer), deadline))
        line, _, rest = self._buffer.partition(b"\n")
        self._buffer = bytearray(rest)
        return bytes(line)

    def _jpeg(self, deadline: float) -> tuple[int, bytes]:
        line = self._line(deadline)
        try:
            header = json.loads(line)
            if not isinstance(header, dict) or set(header) != {"seq", "length", "rect", "monitor"}:
                raise ValueError
            seq, length, rect, monitor = (header[name] for name in ("seq", "length", "rect", "monitor"))
            if (
                type(seq) is not int
                or not self._last_seq < seq < 2**64
                or type(length) is not int
                or not 4 < length <= MAX_JPEG
                or not isinstance(rect, list)
                or not all(type(v) is int for v in rect)
                or tuple(rect) != self.target.rect
                or monitor != self.target.monitor
            ):
                raise ValueError
        except (TypeError, ValueError) as exc:
            raise ValueError("The reviewed frame was stale or did not match the approved window and monitor.") from exc
        jpeg = bytearray(self._buffer)
        if len(jpeg) > length:
            raise ValueError("The native Freefall review client returned extraneous frame data.")
        self._buffer.clear()
        while len(jpeg) < length:
            jpeg.extend(self._read(min(length - len(jpeg), 65536), deadline))
        if not jpeg.startswith(b"\xff\xd8\xff") or not jpeg.endswith(b"\xff\xd9"):
            raise ValueError("The reviewed frame was not a valid JPEG.")
        return seq, bytes(jpeg)

    def frame(self) -> bytes:
        """Request a newer compositor frame of the exact reviewed window."""
        self._raise_if_stopped()
        if self._process is None or not self._ready:
            raise ValueError("The reviewed screen session is unavailable.")
        if self._frame_count >= MAX_FRAMES:
            raise ValueError("The reviewed screen session reached its frame limit.")
        if self.cancelled():
            self._lost_screen()
        try:
            self._process.stdin.write(b"frame\n")
        except OSError:
            self._lost_screen()
        self._frame_count += 1
        self._frame_wait = time.monotonic()
        try:
            seq, jpeg = self._jpeg(time.monotonic() + FRAME_TIMEOUT)
        except (ValueError, InterruptedError):
            self.close()
            raise
        finally:
            self._finish_repaint()
        self._raise_if_stopped()
        self._last_seq = seq
        return jpeg


if __name__ == "__main__" and sys.argv[1:] == [REPAINT_REQUEST]:
    try:
        _run_repaint()
    except (AttributeError, ImportError, KeyError, OSError, RuntimeError, StopIteration, TypeError, ValueError):
        pass
