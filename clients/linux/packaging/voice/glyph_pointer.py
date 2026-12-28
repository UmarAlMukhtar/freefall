"""Bind one pointer click to the visible Glyph launcher on Hyprland."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import os
import time
from typing import Callable

from gestures import (
    CURSOR_TOLERANCE,
    GestureInterrupted,
    Target,
    WINDOW_ADDRESS,
    _cursor,
    _cursor_snapshot,
    _integer,
    _interpolate,
    _monitor_snapshot,
    _read,
    _read_hyprctl,
    _rect,
    _transport,
    _window_snapshot,
)


LAUNCHER = "glyph-launcher"
FREEFALL_LAYERS = {"freefall-voice", "freefall-annotation", "freefall-pointer"}
_VERIFY_BATCH = "j/monitors ; j/activewindow ; j/layers ; j/cursorpos"
_JSON_WHITESPACE = " \t\r\n"


@dataclass(frozen=True)
class Layer:
    monitor: str
    level: int
    namespace: str
    address: str
    pid: int
    rect: tuple[int, int, int, int]
    alpha: float


def _parse_layers(raw):
    layers = []
    for monitor, state in raw.items():
        for key, entries in state["levels"].items():
            if key not in {"0", "1", "2", "3"} or not isinstance(entries, list):
                raise ValueError("Unsupported layer layout.")
            for item in entries:
                namespace = item["namespace"]
                if key in {"0", "1"} and namespace != LAUNCHER:
                    continue
                address = item["address"]
                alpha = item.get("alpha", 1)
                if (
                    not isinstance(namespace, str)
                    or not isinstance(address, str)
                    or not WINDOW_ADDRESS.fullmatch(address)
                    or type(alpha) not in (int, float)
                    or not 0 <= alpha <= 1
                ):
                    raise ValueError("Could not identify a desktop layer.")
                layers.append(
                    Layer(
                        monitor,
                        int(key),
                        namespace,
                        address.casefold(),
                        _integer(item["pid"], 2, 2**31 - 1),
                        _rect(item["x"], item["y"], item["w"], item["h"]),
                        float(alpha),
                    )
                )
    return layers


def _layers():
    return _parse_layers(_read("layers"))


def _parse_foreground(raw):
    return None if raw == {} else _window_snapshot(raw)


def _foreground():
    return _parse_foreground(_read("activewindow"))


def _parse_display(monitors):
    focused = [monitor for monitor in monitors if monitor.get("focused") is True]
    if len(focused) != 1:
        raise ValueError("Could not identify the focused display.")
    raw = focused[0]
    ident = _integer(raw["id"], 0, 2**31 - 1)
    workspace = _integer(raw["activeWorkspace"]["id"], 1, 2**31 - 1)
    return ident, workspace, _monitor_snapshot(monitors, ident, workspace)


def _display():
    return _parse_display(_read("monitors"))


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("The compositor returned ambiguous object keys.")
    return result


def _invalid_constant(_value):
    raise ValueError("The compositor returned nonstandard JSON.")


def _decode_batch(output):
    """Read the four ordered, whitespace-separated replies in a Hyprland batch."""
    data = output.decode("utf-8").lstrip(_JSON_WHITESPACE)
    decoder = json.JSONDecoder(object_pairs_hook=_unique_keys, parse_constant=_invalid_constant)
    snapshots = []
    position = 0
    for expected in (list, dict, dict, dict):
        value, next_position = decoder.raw_decode(data, position)
        if type(value) is not expected or (next_position < len(data) and data[next_position] not in _JSON_WHITESPACE):
            raise ValueError("Unexpected Hyprland snapshot reply.")
        snapshots.append(value)
        position = next_position
        while position < len(data) and data[position] in _JSON_WHITESPACE:
            position += 1
    if position != len(data):
        raise ValueError("Unexpected data after the Hyprland snapshot.")
    return snapshots


def _session():
    session = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
    display = os.environ.get("WAYLAND_DISPLAY")
    if not session or not display:
        raise ValueError("Hyprland pointer control is unavailable.")
    return f"{session}\x00{display}"


def _other_layers(layers):
    return frozenset(item for item in layers if item.namespace not in FREEFALL_LAYERS | {LAUNCHER})


def _contains(point, rect):
    x, y, width, height = rect
    return x <= point[0] < x + width and y <= point[1] < y + height


class Guard:
    """Follow the same display, layer and cursor from opening through one click."""

    def __init__(self, check: Callable[[], None]):
        self._check = check
        self._target = None
        self._launcher = None
        self._clicked = False

    def before_open(self):
        if self._target is not None:
            raise GestureInterrupted("The launcher request is already active.")
        self._check()
        try:
            self._session = _session()
            self._display = _display()
            self._window = _foreground()
            self._expected = _cursor()
            layers = _layers()
            if any(item.namespace == LAUNCHER for item in layers):
                raise GestureInterrupted("The Glyph launcher is already open.")
            self._other = _other_layers(layers)
            if _foreground() != self._window or math.dist(_cursor(), self._expected) > CURSOR_TOLERANCE:
                raise ValueError("The desktop changed.")
            ident, workspace, (name, rect, scale, transform) = self._display
            if self._window is not None and (self._window[4] != workspace or self._window[6] != ident):
                raise ValueError("The foreground is on a different display.")
            if not _contains(self._expected, rect):
                raise ValueError("The pointer is on another display.")
            window = self._window or (0, "", "", "", workspace, rect, ident)
            target = Target(*window, name, rect, scale, transform, self._expected, time.monotonic(), self._session)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise GestureInterrupted("Could not verify the desktop before opening Glyph.") from exc
        self._check()
        self._target = target

    def bind(self, width: int, height: int):
        self._check()
        if self._target is None or self._launcher is not None:
            raise GestureInterrupted("Could not establish a fresh Glyph launcher.")
        try:
            candidates = [item for item in _layers() if item.namespace == LAUNCHER]
            if len(candidates) != 1 or type(width) is not int or type(height) is not int:
                raise ValueError("No unique launcher was found.")
            launcher = candidates[0]
            mx, my, mw, mh = self._target.monitor_rect
            if (
                launcher.monitor != self._target.monitor
                or launcher.level != 3
                or launcher.rect[:2] not in {(0, 0), (mx, my)}
                or launcher.rect[2:] != (mw, mh)
                or (width, height) != (mw, mh)
                or launcher.alpha != 1
            ):
                raise ValueError("The launcher and captured display do not match.")
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise GestureInterrupted("Could not verify the visible Glyph launcher.") from exc
        self._verify(launcher)
        self._launcher = launcher

    def _verify(self, launcher):
        self._check()
        try:
            if _session() != self._session:
                raise ValueError("The Hyprland session changed.")
            monitors, window, raw_layers, raw_cursor = _decode_batch(_read_hyprctl("--batch", _VERIFY_BATCH))
            if _parse_display(monitors) != self._display or _parse_foreground(window) != self._window:
                raise ValueError("The display or foreground changed.")
            layers = _parse_layers(raw_layers)
            if [item for item in layers if item.namespace == LAUNCHER] != [launcher]:
                raise ValueError("The launcher changed.")
            if _other_layers(layers) != self._other:
                raise ValueError("The visible layers changed.")
            cursor = _cursor_snapshot(raw_cursor)
            if math.dist(cursor, self._expected) > CURSOR_TOLERANCE:
                raise ValueError("The pointer moved.")
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as exc:
            raise GestureInterrupted(
                "Pointer control stopped because the launcher, desktop or cursor changed."
            ) from exc
        self._check()
        return cursor, layers

    def verify(self):
        if self._launcher is None or self._clicked:
            raise GestureInterrupted("No current Glyph target is available.")
        self._verify(self._launcher)

    def activate(self, point: tuple[int, int], mark: Callable, revalidate: Callable):
        if self._launcher is None or self._clicked:
            raise GestureInterrupted("No current Glyph target is available.")
        mx, my, width, height = self._target.monitor_rect
        if (
            not isinstance(point, tuple)
            or len(point) != 2
            or any(type(value) is not int for value in point)
            or not _contains(point, (1, 1, width - 2, height - 2))
        ):
            raise GestureInterrupted("The Glyph target is outside the display.")
        start = self._expected
        destination = mx + point[0], my + point[1]
        try:
            with _transport(self._target, self._check) as pointer:
                for step in range(1, 5):
                    self._verify(self._launcher)
                    position = _interpolate(start, destination, step / 4)
                    pointer.send(f"move {position[0] - mx} {position[1] - my}")
                    self._expected = position
                    # Confirm movement before drawing the marker. The full
                    # compositor snapshot is checked before each input.
                    observed = _cursor()
                    if math.dist(observed, position) > CURSOR_TOLERANCE:
                        raise GestureInterrupted("The pointer moved unexpectedly.")
                    mark(round(observed[0] - mx), round(observed[1] - my))
                    if step < 4:
                        time.sleep(0.025)
                if revalidate() is False:
                    raise GestureInterrupted("The Glyph result changed before selection.")
                _, layers = self._verify(self._launcher)
                for item in layers:
                    if (
                        item.monitor == self._launcher.monitor
                        and item.namespace not in {LAUNCHER, "freefall-annotation", "freefall-pointer"}
                        and item.level >= self._launcher.level
                        and (_contains(destination, item.rect) or _contains(point, item.rect))
                    ):
                        raise GestureInterrupted("Another surface covers the Glyph result.")
                self._clicked = True
                pointer.send("click")
        except (ValueError, OSError) as exc:
            if isinstance(exc, GestureInterrupted):
                raise
            raise GestureInterrupted("Could not complete the Glyph pointer gesture.") from exc

    def closed(self, *, observe: Callable[[], None] | None = None) -> bool:
        """Read launcher state after committing input, under an optional read guard."""
        if not self._clicked:
            return False
        if observe is not None:
            observe()
        try:
            return _session() == self._session and not any(item.namespace == LAUNCHER for item in _layers())
        except (AttributeError, KeyError, TypeError, ValueError):
            return False
