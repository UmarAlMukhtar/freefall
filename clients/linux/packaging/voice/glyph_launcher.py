"""Drive an application search through the visible Glyph launcher."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import time

import glyph_pointer
import local_actions


IPC_TIMEOUT = 0.8
OPEN_TIMEOUT = 2.0
SEARCH_TIMEOUT = 2.0
LAUNCH_TIMEOUT = 5.0
POLL_INTERVAL = 0.06
RESULT_LIMIT = 80
FIELD_SETTLING_TOLERANCE = 0.001
LEGACY_APPEND_LIMIT = 4
MAX_APPEND_LIMIT = 8
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()+&'-]{0,63}\Z")
DESKTOP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")


def _unverified():
    return ValueError("Could not verify the visible Glyph launcher result.")


def _shell_path():
    override = os.environ.get("FREEFALL_GLYPH_SHELL")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = Path(override) if override else config / "quickshell/glyph/shell.qml"
    if not path.is_absolute() or path.name != "shell.qml":
        raise _unverified()
    try:
        info = path.stat()
    except OSError:
        raise _unverified() from None
    if info.st_uid not in (0, os.getuid()) or not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022:
        raise _unverified()
    return path


def _call(path, method, *args):
    try:
        done = subprocess.run(
            ["/usr/bin/qs", "ipc", "-p", str(path), "call", "--", "freefallGlyph", method, *map(str, args)],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=IPC_TIMEOUT,
        )
        if len(done.stdout) > 64_000:
            raise _unverified()
        return json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise _unverified() from None


def _state(value, *, activated=False):
    if (
        not isinstance(value, dict)
        or type(value.get("shown")) is not bool
        or type(value.get("engaged")) is not bool
        or type(value.get("interrupted", False)) is not bool
    ):
        raise _unverified()
    if value.get("interrupted") and not (activated and not value["shown"]):
        raise glyph_pointer.GestureInterrupted("Glyph search was interrupted.")
    return value


def _append_limit(state):
    limit = state.get("appendLimit", LEGACY_APPEND_LIMIT)
    if type(limit) is not int or not 1 <= limit <= MAX_APPEND_LIMIT:
        raise _unverified()
    return limit


def _rect(value, width, height):
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(type(number) not in (int, float) or not -16384 <= number <= 16384 for number in value)
    ):
        raise _unverified()
    left, top, w, h = value
    if not (left >= 0 and top >= 0 and w >= 2 and h >= 2 and left + w <= width and top + h <= height):
        raise _unverified()
    return tuple(value)


def _field(state, query):
    width, height = state.get("width"), state.get("height")
    if (
        not state["shown"]
        or not state["engaged"]
        or state.get("ready") is not True
        or state.get("query") != query
        or type(state.get("caret")) is not int
        or state["caret"] != len(query)
        or type(width) is not int
        or type(height) is not int
        or not 1 <= width <= 16384
        or not 1 <= height <= 16384
    ):
        raise _unverified()
    return width, height, _rect(state.get("field"), width, height)


def _same_field(state, query, expected):
    width, height, bounds = _field(state, query)
    # The settled Qt transform may still finish rounding the field bounds.
    return (width, height) == expected[:2] and all(
        math.isclose(current, prior, rel_tol=0, abs_tol=FIELD_SETTLING_TOLERANCE)
        for current, prior in zip(bounds, expected[2])
    )


def _destination(rect):
    left, top, w, h = rect
    return math.floor(left + w / 2), math.floor(top + h / 2)


def _distance_to_rect(point, rect):
    x, y = point
    left, top, w, h = rect
    return math.hypot(max(left - x, x - left - w, 0), max(top - y, y - top - h, 0))


def _target(state, desktop_id, display_name, width, height):
    results = state.get("results")
    if not isinstance(results, list) or len(results) > RESULT_LIMIT:
        raise _unverified()
    matches = []
    bounds = []
    for index, item in enumerate(results):
        if not isinstance(item, dict) or type(item.get("id")) is not str or type(item.get("name")) is not str:
            raise _unverified()
        bounds.append(_rect(item.get("rect"), width, height))
        id_matches = item["id"].removesuffix(".desktop") == desktop_id.removesuffix(".desktop")
        name_matches = item["name"].casefold() == display_name.casefold()
        if id_matches or name_matches:
            matches.append((index, id_matches and name_matches))
    if not matches:
        return None
    if len(matches) != 1 or not matches[0][1]:
        raise _unverified()
    index, _ = matches[0]
    chosen = bounds[index]
    point = _destination(chosen)
    tolerance = glyph_pointer.CURSOR_TOLERANCE
    left, top, w, h = chosen
    x, y = point
    if not (left + tolerance < x < left + w - tolerance and top + tolerance < y < top + h - tolerance):
        raise _unverified()
    if any(i != index and _distance_to_rect(point, other) <= tolerance for i, other in enumerate(bounds)):
        raise _unverified()
    return chosen


def _poll(timeout, read, check):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        check()
        if result := read():
            return result
        time.sleep(POLL_INTERVAL)
    raise _unverified()


def launch(
    desktop_id, display_name, keys, *, check, progress, observe=None, remember_window=None, before_activate=None
) -> bool:
    """Open Glyph, search and click one matching application, then verify focus."""
    if (
        type(desktop_id) is not str
        or not DESKTOP_ID.fullmatch(desktop_id)
        or type(display_name) is not str
        or display_name != display_name.strip()
        or not NAME.fullmatch(display_name)
        or not keys
        or (before_activate is None) != (remember_window is None)
        or (before_activate is not None and not (callable(before_activate) and callable(remember_window)))
    ):
        raise _unverified()
    check()
    shell = _shell_path()
    guard = glyph_pointer.Guard(check)
    guard.before_open()
    if _state(_call(shell, "inspect")) != {"shown": False, "engaged": False}:
        raise _unverified()

    owned = False
    try:
        progress("Opening Glyph")
        check()
        opened = _call(shell, "begin")
        owned = isinstance(opened, dict) and opened.get("engaged") is True
        _state(opened)
        if not owned or not opened["shown"]:
            raise _unverified()
        append_limit = _append_limit(opened)

        def ready():
            state = _state(_call(shell, "inspect"))
            if state.get("ready") is True and _append_limit(state) != append_limit:
                raise _unverified()
            return _field(state, "") if state.get("ready") is True else None

        field = _poll(OPEN_TIMEOUT, ready, check)
        width, height, _ = field
        guard.bind(width, height)
        progress("Searching for the app in Glyph")
        prefix = ""
        chunk_size = min(append_limit, math.ceil(len(display_name) / 4))
        for start in range(0, len(display_name), chunk_size):
            chunk = display_name[start : start + chunk_size]
            # The bridge validates the currently focused field and old prefix before insertion.
            guard.verify()
            state = _state(_call(shell, "append", prefix, chunk))
            prefix += chunk
            if _append_limit(state) != append_limit or not _same_field(state, prefix, field):
                raise _unverified()

        def read_target():
            guard.verify()
            state = _state(_call(shell, "inspect"))
            if _append_limit(state) != append_limit or not _same_field(state, prefix, field):
                raise _unverified()
            return _target(state, desktop_id, display_name, width, height)

        rect = _poll(SEARCH_TIMEOUT, read_target, check)

        def revalidate():
            if before_activate is not None and before_activate() is False:
                raise _unverified()
            if read_target() != rect:
                raise _unverified()

        def mark(x, y):
            if _call(shell, "mark", x, y) != {"ok": True}:
                raise _unverified()
            return True

        progress("Selecting the visible result")
        guard.activate(_destination(rect), mark=mark, revalidate=revalidate)
        postcheck = observe if observe is not None else check

        def launch_closed():
            return not _state(_call(shell, "inspect"), activated=True)["shown"] and guard.closed(observe=postcheck)

        def foreground_identity():
            return local_actions._window_identity(local_actions._hypr_windows("activewindow"), keys)

        _poll(LAUNCH_TIMEOUT, launch_closed, postcheck)
        identity = _poll(LAUNCH_TIMEOUT, foreground_identity, postcheck)
        if remember_window is not None:
            postcheck()
            if not guard.closed(observe=postcheck) or foreground_identity() != identity:
                raise _unverified()
            postcheck()
            remember_window(identity)
        return True
    finally:
        if owned:
            try:
                _call(shell, "release")
            except ValueError:
                # The bridge lease also releases transactions after a lost IPC response.
                pass
