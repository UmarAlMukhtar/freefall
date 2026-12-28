"""Execute reviewed foreground pointer and navigation gestures on Hyprland.

The caller supplies a reviewed gesture, live stop and lock checks, and independent
read-back. A compositor acknowledgement only confirms input dispatch.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
import json
import math
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

import preferences


Point = tuple[int, int]
Rect = tuple[int, int, int, int]
TRANSPORT = Path(__file__).resolve().with_name("freefall-gesture")
HYPRCTL = "/usr/bin/hyprctl"
FRAME_AGE = 3.0
CURSOR_TOLERANCE = 1.25
EDGE_INSET = 4
MAX_DRAG_DISTANCE = 1200
HOLD_SECONDS = 0.6
HOLD_POLL_SECONDS = 0.04
MAX_DETENTS = 5
MAX_EXTENT = 16384
MAX_ORIGIN = 65536
WINDOW_ADDRESS = re.compile(r"0x[1-9a-f][0-9a-f]{0,15}", re.I)
OUTPUT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}")
PRIVATE = re.compile(
    r"terminal|konsole|kitty|alacritty|foot|wezterm|xterm|ghostty|tilix|"
    r"yakuake|password|passphrase|passcode|keepass|bitwarden|1password|"
    r"keyring|wallet|polkit|pinentry|freefall|hyprlock|swaylock|gtklock|"
    r"greeter|authenticator|seahorse|codex|two.factor|sign[ -]?in|"
    r"log[ -]?in|payment|checkout|sudo|authentication",
    re.I,
)

NAVIGATION_KEYS = {
    "ctrl+f": ("CTRL", "F"),
    "ctrl+l": ("CTRL", "L"),
    "ctrl+plus": ("CTRL", "equal"),
    "ctrl+minus": ("CTRL", "minus"),
    "ctrl+0": ("CTRL", "0"),
    "f11": ("", "F11"),
    "tab": ("", "Tab"),
    "shift+tab": ("SHIFT", "Tab"),
    "pageup": ("", "Page_Up"),
    "pagedown": ("", "Page_Down"),
    "left": ("", "Left"),
    "right": ("", "Right"),
    "up": ("", "Up"),
    "down": ("", "Down"),
    "home": ("", "Home"),
    "end": ("", "End"),
}
_BROWSER_KEYS = frozenset(("ctrl+l", "ctrl+plus", "ctrl+minus", "ctrl+0", "f11"))
BROWSER_CLOSE_TAB = "ctrl+w"
BROWSER_CLOSE_WINDOW = "close window"
_BROWSERS = frozenset(
    (
        "brave",
        "brave-browser",
        "com.brave.browser",
        "firefox",
        "org.mozilla.firefox",
        "chromium",
        "chromium-browser",
        "org.chromium.chromium",
        "google-chrome",
        "google-chrome-stable",
        "com.google.chrome",
        "microsoft-edge",
        "microsoft-edge-stable",
        "com.microsoft.edge",
        "vivaldi-stable",
        "com.vivaldi.vivaldi",
    )
)


@dataclass(frozen=True, slots=True)
class Target:
    pid: int
    address: str
    app: str
    title: str
    workspace: int
    rect: Rect
    monitor_id: int
    monitor: str
    monitor_rect: Rect
    scale: float
    transform: int
    cursor: tuple[float, float]
    observed_at: float
    session: str

    def same_view(self, other: Target) -> bool:
        return isinstance(other, Target) and all(
            getattr(self, field.name) == getattr(other, field.name)
            for field in fields(self)
            if field.name not in ("cursor", "observed_at")
        )


@dataclass(frozen=True, slots=True)
class Gesture:
    kind: str
    at: Point
    end: Point | None = None
    detents: int = 0
    shortcut: str = ""


@dataclass(frozen=True, slots=True)
class Outcome:
    dispatched: bool
    verified: bool
    evidence: str | None


class GestureInterrupted(InterruptedError):
    """An interrupted gesture may have partially executed."""


class FreshFrameUnavailable(ValueError):
    """The authorized monitor did not emit a newer frame in time."""


def _binary_available() -> bool:
    try:
        entry = TRANSPORT.lstat()
        return (
            stat.S_ISREG(entry.st_mode)
            and entry.st_uid in (0, os.getuid())
            and not entry.st_mode & 0o022
            and os.access(TRANSPORT, os.X_OK)
        )
    except OSError:
        return False


def available() -> bool:
    """Check the advertised transport without binding a virtual pointer."""
    if (
        not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        or not os.environ.get("WAYLAND_DISPLAY")
        or not os.access(HYPRCTL, os.X_OK)
        or not _binary_available()
    ):
        return False
    try:
        probe = subprocess.run(
            [str(TRANSPORT), "--probe"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=1,
            check=False,
        )
        return probe.returncode == 0 and probe.stdout == b"pointer=2\n"
    except (OSError, subprocess.TimeoutExpired):
        return False


def _read_hyprctl(*args: str) -> bytes:
    try:
        result = subprocess.run(
            [HYPRCTL, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=0.3,
            check=True,
        )
        if len(result.stdout) > 1_000_000:
            raise ValueError
        return result.stdout
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError("Could not read the current Hyprland desktop state.") from exc


def _read(command: str):
    output = _read_hyprctl(command, "-j")
    try:
        return json.loads(output)
    except ValueError as exc:
        raise ValueError("Could not read the current Hyprland desktop state.") from exc


def _integer(value, lo: int, hi: int) -> int:
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError("Unsupported Hyprland geometry.")
    return value


def _rect(x, y, width, height) -> Rect:
    return (
        _integer(x, -MAX_ORIGIN, MAX_ORIGIN),
        _integer(y, -MAX_ORIGIN, MAX_ORIGIN),
        _integer(width, 1, MAX_EXTENT),
        _integer(height, 1, MAX_EXTENT),
    )


def _label(value) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("Could not identify the foreground application.")
    return value


def _window_snapshot(window: dict) -> tuple:
    try:
        address = window["address"]
        app = _label(window.get("class"))
        initial_app = _label(window.get("initialClass"))
        title = _label(window.get("title"))
        if (
            not isinstance(address, str)
            or not WINDOW_ADDRESS.fullmatch(address)
            or not app.strip()
            or PRIVATE.search(" ".join((app, initial_app, title)))
            or window.get("mapped") is not True
            or window.get("hidden") is True
            or window.get("pinned") is True
        ):
            raise ValueError("This foreground window is unavailable for pointer gestures.")
        return (
            _integer(window["pid"], 2, 2**31 - 1),
            address.casefold(),
            app,
            title,
            _integer(window["workspace"]["id"], 1, 2**31 - 1),
            _rect(*window["at"], *window["size"]),
            _integer(window["monitor"], 0, 2**31 - 1),
        )
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("No supported foreground window was found.") from exc


def _inactive_special_workspace(value) -> bool:
    # Hyprland 0.57.1 reports its inactive special workspace with three
    # empty strings and no id. Older responses can include an explicit zero.
    empty = {"address": "", "type": "", "name": ""}
    if not isinstance(value, dict):
        return False
    if "id" not in value:
        return value == empty
    return (
        type(value["id"]) is int
        and value["id"] == 0
        and value.keys() <= empty.keys() | {"id"}
        and all(value.get(key, "") == expected for key, expected in empty.items())
    )


def _monitor_snapshot(monitors, ident: int, workspace: int) -> tuple:
    try:
        candidates = [item for item in monitors if item["id"] == ident]
        if len(candidates) != 1:
            raise ValueError("Could not identify this display.")
        monitor = candidates[0]
        name = monitor["name"]
        scale = monitor["scale"]
        transform = monitor["transform"]
        if (
            not isinstance(name, str)
            or not OUTPUT_NAME.fullmatch(name)
            or monitor.get("activeWorkspace", {}).get("id") != workspace
            or not _inactive_special_workspace(monitor.get("specialWorkspace"))
            or monitor.get("focused") is not True
            or monitor.get("disabled") is True
            or monitor.get("dpmsStatus") is False
            or monitor.get("mirrorOf") not in (None, "", "none")
        ):
            raise ValueError("This display is unavailable for pointer gestures.")
        if type(scale) not in (int, float) or not 0.5 <= scale <= 4 or type(transform) is not int or transform != 0:
            raise ValueError("Pointer gestures require a supported unrotated display.")
        width = _integer(monitor["width"], 1, MAX_EXTENT)
        height = _integer(monitor["height"], 1, MAX_EXTENT)
        rect = _rect(monitor["x"], monitor["y"], int(width / scale), int(height / scale))
        return name, rect, float(scale), transform
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError("Could not read the focused display geometry.") from exc


def _cursor_snapshot(raw) -> tuple[float, float]:
    try:
        pos = raw["x"], raw["y"]
        if all(type(v) in (int, float) and abs(v) <= MAX_ORIGIN and math.isfinite(v) for v in pos):
            return pos
    except (KeyError, TypeError):
        pass
    raise ValueError("Could not read the current cursor position.")


def _cursor() -> tuple[float, float]:
    return _cursor_snapshot(_read("cursorpos"))


def _require_unlocked(locked: Callable[[], bool]):
    if locked() is not False:
        raise GestureInterrupted("Pointer control stopped because the desktop is locked.")


def is_browser(target: Target) -> bool:
    return target.app.casefold() in _BROWSERS


def browser_window_closed(target: Target, *, locked: Callable[[], bool]) -> bool:
    """Verify that the reviewed compositor window has gone away."""
    _require_unlocked(locked)
    clients = _read("clients")
    _require_unlocked(locked)
    if not isinstance(clients, list) or any(
        not isinstance(client, dict)
        or not isinstance(client.get("address"), str)
        or not WINDOW_ADDRESS.fullmatch(client["address"])
        for client in clients
    ):
        raise ValueError("The compositor did not return the open windows.")
    return all(client["address"].casefold() != target.address for client in clients)


def capture_target(*, locked: Callable[[], bool]) -> Target:
    """Snapshot the focused window, cursor and display for review."""
    _require_unlocked(locked)
    session = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    display = os.environ.get("WAYLAND_DISPLAY")
    if not session or not display:
        raise ValueError("Hyprland pointer control is unavailable in this session.")
    before = time.monotonic()
    window = _window_snapshot(_read("activewindow"))
    monitor = _monitor_snapshot(_read("monitors"), window[-1], window[4])
    cursor = _cursor()
    if window != _window_snapshot(_read("activewindow")) or time.monotonic() - before > 0.6:
        raise GestureInterrupted("The foreground changed while checking pointer control.")
    _require_unlocked(locked)
    return Target(*window, *monitor, cursor, before, f"{session}\x00{display}")


def fullscreen_state(target: Target, *, locked: Callable[[], bool], allow_geometry_change: bool = False) -> bool | None:
    """Read matching app and compositor fullscreen flags on a verified browser."""
    if not isinstance(target, Target) or target.app.casefold() not in _BROWSERS:
        return None
    try:
        first = capture_target(locked=locked)
        comparable = replace(first, rect=target.rect) if allow_geometry_change is True else first
        if not target.same_view(comparable):
            return None

        def flags():
            window = _read("activewindow")
            identity = first.pid, first.address, first.app, first.title, first.workspace, first.rect, first.monitor_id
            if _window_snapshot(window) != identity:
                return None
            state, client_state = window.get("fullscreen"), window.get("fullscreenClient")
            if type(state) is int and type(client_state) is int and state == client_state and state in (0, 2):
                return state == 2
            return None

        initial = flags()
        if initial is None or not first.same_view(capture_target(locked=locked)):
            return None
        current = flags()
        _require_unlocked(locked)
        return current if initial is current else None
    except ValueError:
        return None


def _inside(point: Point, rect: Rect) -> bool:
    x, y, width, height = rect
    return x + EDGE_INSET <= point[0] < x + width - EDGE_INSET and y + EDGE_INSET <= point[1] < y + height - EDGE_INSET


def navigation_key(text: str) -> str | None:
    """Recognize a single explicit, fixed navigation shortcut."""
    if not isinstance(text, str) or len(text) > 64 or not re.fullmatch(r"[A-Za-z0-9 +._!?=-]+", text):
        return None
    request = " ".join(text.lower().split()).rstrip(" .!?")
    if (match := re.fullmatch(r"(?:press|hit) (.+)", request)) is None:
        return None
    key = match[1]
    key = re.sub(r"^(?:control|ctrl)(?:\s*\+\s*|\s+)", "ctrl+", key)
    key = re.sub(r"^shift(?:\s*\+\s*|\s+)", "shift+", key)
    key = {
        "page up": "pageup",
        "page down": "pagedown",
        "left arrow": "left",
        "right arrow": "right",
        "up arrow": "up",
        "down arrow": "down",
        "arrow left": "left",
        "arrow right": "right",
        "arrow up": "up",
        "arrow down": "down",
        "ctrl+equal": "ctrl+plus",
        "ctrl+equals": "ctrl+plus",
        "ctrl+=": "ctrl+plus",
        "ctrl++": "ctrl+plus",
        "ctrl+-": "ctrl+minus",
    }.get(key, key)
    return key if key in NAVIGATION_KEYS else None


def _check_shape(target: Target, gesture: Gesture):
    if not isinstance(gesture, Gesture) or gesture.kind not in ("click", "move", "drag", "scroll", "hold", "key"):
        raise ValueError("Unsupported pointer gesture.")
    if (gesture.end is not None) != (gesture.kind == "drag"):
        raise ValueError("Wrong number of pointer positions.")
    allowed_detents = type(gesture.detents) is int and (
        1 <= abs(gesture.detents) <= MAX_DETENTS if gesture.kind == "scroll" else gesture.detents == 0
    )
    if not allowed_detents:
        raise ValueError("Unsupported scroll amount.")
    if gesture.kind == "key":
        browser_close = gesture.shortcut in (BROWSER_CLOSE_TAB, BROWSER_CLOSE_WINDOW)
        if type(gesture.shortcut) is not str or (gesture.shortcut not in NAVIGATION_KEYS and not browser_close):
            raise ValueError("Unsupported navigation shortcut.")
        if (gesture.shortcut in _BROWSER_KEYS or browser_close) and not is_browser(target):
            raise ValueError("That shortcut is supported only in a known browser.")
    elif gesture.shortcut != "":
        raise ValueError("A pointer gesture cannot include a shortcut.")
    points = (gesture.at, gesture.end) if gesture.end is not None else (gesture.at,)
    for point in points:
        if (
            type(point) is not tuple
            or len(point) != 2
            or any(type(v) is not int for v in point)
            or not _inside(point, target.rect)
            or not _inside(point, target.monitor_rect)
        ):
            raise ValueError("The reviewed position is outside the visible application.")
    if gesture.end is not None and not 1 <= math.dist(gesture.at, gesture.end) <= MAX_DRAG_DISTANCE:
        raise ValueError("The reviewed drag distance is unsupported.")


class _Transport:
    def __init__(self, process: subprocess.Popen, check: Callable[[], None]):
        self.process = process
        self.check = check
        self.buffer = bytearray()

    def expect(self, expected: bytes):
        assert self.process.stdout is not None
        expires = time.monotonic() + 0.5
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while b"\n" not in self.buffer:
                self.check()
                if time.monotonic() >= expires:
                    raise ValueError("The compositor did not acknowledge the pointer gesture.")
                if selector.select(0.02):
                    received = os.read(self.process.stdout.fileno(), 64)
                    if not received or len(self.buffer) + len(received) > 64:
                        raise ValueError("The compositor refused the pointer gesture.")
                    self.buffer.extend(received)
        answer, _, rest = self.buffer.partition(b"\n")
        self.buffer = bytearray(rest)
        self.check()
        if answer != expected:
            raise ValueError("The compositor refused the pointer gesture.")

    def send(self, line: str):
        assert self.process.stdin is not None
        self.check()
        try:
            self.process.stdin.write((line + "\n").encode("ascii"))
        except OSError as exc:
            raise ValueError("The compositor pointer transport disconnected.") from exc
        self.expect(b"ok")


@contextmanager
def _transport(target: Target, check: Callable[[], None]):
    if not _binary_available():
        raise ValueError("The local pointer transport is unavailable.")
    _, _, width, height = target.monitor_rect
    try:
        process = subprocess.Popen(
            [str(TRANSPORT), "--pointer", target.monitor, str(width), str(height)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
        )
    except OSError as exc:
        raise ValueError("Could not start the local pointer transport.") from exc
    try:
        transport = _Transport(process, check)
        transport.expect(b"ready")
        yield transport
    finally:
        # EOF releases held input, including after a failed drag.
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


def _interpolate(start: Point, end: Point, fraction: float) -> Point:
    return round(start[0] + (end[0] - start[0]) * fraction), round(start[1] + (end[1] - start[1]) * fraction)


def _send_navigation_key(target: Target, shortcut: str):
    # Hyprland's target-bound atomic shortcut dispatcher handles both events.
    # Only fixed tokens and a validated hex window address enter the Lua expression.
    if not WINDOW_ADDRESS.fullmatch(target.address):
        raise ValueError("The navigation shortcut could not be bound to the approved window.")
    if shortcut == BROWSER_CLOSE_WINDOW:
        if not is_browser(target):
            raise ValueError("This window close requires a browser.")
        # Request an ordinary compositor window close, equivalent to its
        # close button. The browser can keep the window and prompt for drafts.
        request = f'hl.dsp.window.close({{ window = "address:{target.address}" }})'
    else:
        binding = (
            ("CTRL", "W") if shortcut == BROWSER_CLOSE_TAB and is_browser(target) else NAVIGATION_KEYS.get(shortcut)
        )
        if binding is None:
            raise ValueError("The navigation shortcut could not be bound to the approved window.")
        modifiers, key = binding
        request = (
            f'hl.dsp.send_shortcut({{ mods = "{modifiers}", key = "{key}", window = "address:{target.address}" }})'
        )
    try:
        result = subprocess.run(
            [HYPRCTL, "dispatch", request],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=0.4,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GestureInterrupted(
            "The desktop did not confirm the shortcut. Check the app before trying again."
        ) from exc
    except OSError as exc:
        raise ValueError("The desktop shortcut dispatcher is unavailable.") from exc
    if result.returncode != 0 or result.stdout.strip() != b"ok":
        raise ValueError("The desktop could not confirm the shortcut. Check the app before trying again.")


def _execute_pointer(target, gesture, options, check, check_view):
    monitor_x, monitor_y, _, _ = target.monitor_rect
    with _transport(target, check) as pointer:
        check_view(target.cursor)
        if time.monotonic() - target.observed_at > FRAME_AGE:
            raise GestureInterrupted("The reviewed application target expired.")

        def move(point: Point):
            pointer.send(f"move {point[0] - monitor_x} {point[1] - monitor_y}")
            check_view(point)

        move(gesture.at)
        if gesture.kind == "click":
            pointer.send("click")
        elif gesture.kind == "scroll":
            pointer.send(f"scroll {gesture.detents}")
        elif gesture.kind == "hold":
            # Include the dispatch/acknowledgement interval so an unusually
            # slow acknowledgement cannot extend the reviewed hold.
            release_at = time.monotonic() + HOLD_SECONDS
            pointer.send("down")
            while True:
                check_view(gesture.at)
                remaining = release_at - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(HOLD_POLL_SECONDS, remaining))
            pointer.send("up")
        elif gesture.end is not None:
            duration = preferences.POINTER_DURATION[options.get("pointer_speed", "normal")]
            pointer.send("down")
            previous = gesture.at
            steps = 5
            for i in range(1, steps + 1):
                time.sleep(duration / steps)
                check_view(previous)
                point = _interpolate(gesture.at, gesture.end, i / steps)
                move(point)
                previous = point
            pointer.send("up")


def execute(
    target: Target,
    gesture: Gesture,
    *,
    authorized: Callable[[], bool],
    cancelled: Callable[[], bool],
    locked: Callable[[], bool],
    verify: Callable[[], str | None],
) -> Outcome:
    """Dispatch at most one reviewed gesture, then inspect fresh app state."""
    options = preferences.load()
    if options.get("reviewed_gestures") is not True:
        raise ValueError("Enable reviewed pointer gestures in the Freefall assistant settings first.")
    if not isinstance(target, Target):
        raise ValueError("The reviewed application target was missing.")
    _check_shape(target, gesture)
    if not 0 <= time.monotonic() - target.observed_at <= FRAME_AGE:
        raise GestureInterrupted("The reviewed application target expired.")

    # These callbacks must be synchronous cached state queries. The lock
    # callback is also consulted by capture_target() when checking focus.
    def check():
        if cancelled() is not False or authorized() is not True:
            raise GestureInterrupted("Pointer control was stopped.")
        _require_unlocked(locked)

    def check_view(expected: tuple[float, float]):
        check()
        try:
            current = capture_target(locked=locked)
        except ValueError as exc:
            raise GestureInterrupted("Pointer control stopped because the foreground could not be verified.") from exc
        if not target.same_view(current):
            raise GestureInterrupted("Pointer control stopped because the foreground changed.")
        if math.dist(current.cursor, expected) > CURSOR_TOLERANCE:
            raise GestureInterrupted("Pointer control stopped because the cursor moved.")
        check()

    check_view(target.cursor)
    if gesture.kind == "key":
        if time.monotonic() - target.observed_at > FRAME_AGE:
            raise GestureInterrupted("The reviewed application target expired.")
        _send_navigation_key(target, gesture.shortcut)
    else:
        _execute_pointer(target, gesture, options, check, check_view)
    check()
    try:
        evidence = verify()
    except FreshFrameUnavailable:
        # The completed gesture is a receipt, even if a quiescent app never
        # produces another PipeWire buffer. Recheck the independent session
        # state. Closing the exhausted frame stream is not a user stop.
        _require_unlocked(locked)
        current = capture_target(locked=locked)
        if not target.same_view(current) or preferences.load().get("reviewed_gestures") is not True:
            raise GestureInterrupted("Pointer control stopped because the active view or permission changed.") from None
        return Outcome(True, False, None)
    except GestureInterrupted:
        raise
    except (OSError, ValueError):
        evidence = None
    check()
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence) > 512:
        evidence = None
    return Outcome(True, evidence is not None, evidence)
