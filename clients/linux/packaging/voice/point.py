"""Display a temporary local outline around an explicitly named visible control."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dictation import (
    BLOCKED_ROLES,
    FRAME_ROLES,
    MAX_APPS,
    MAX_DEPTH,
    MAX_NODES,
    MAX_WINDOWS,
    SECURE_APP,
    SECURE_VALUE,
    VISIBLE_STATES,
    children,
    has_states,
    roles,
    secure_attributes,
    warm_renderer,
)

PREFIX = re.compile(r"^(?:(?:please|(?:can|could|would)\s+you)[\s,:;.!?—–-]+)+", re.I)
REQUEST = re.compile(
    r"^(point(?:\s+me)?\s+(?:towards?|to|at)|point\s+out|highlight|circle|show\s+me\s+where|where\s+is)"
    r"(?=$|[\s,:;.!?—–-])",
    re.I,
)
CONTROL_ROLES = (
    "ROLE_PUSH_BUTTON",
    "ROLE_TOGGLE_BUTTON",
    "ROLE_CHECK_BOX",
    "ROLE_RADIO_BUTTON",
    "ROLE_COMBO_BOX",
    "ROLE_MENU_ITEM",
    "ROLE_CHECK_MENU_ITEM",
    "ROLE_RADIO_MENU_ITEM",
    "ROLE_PAGE_TAB",
    "ROLE_LINK",
    "ROLE_SWITCH",
    "ROLE_SLIDER",
    "ROLE_MENU",
    "ROLE_TOOL_BAR",
)
READ_ONLY_ROLES = ("ROLE_LIST_ITEM", "ROLE_TREE_ITEM", "ROLE_TABLE_CELL", "ROLE_LABEL", "ROLE_STATIC", "ROLE_HEADING")
CONTROL_SUFFIX = re.compile(r"\s+(?:button|control|tab|link|menu|switch)$", re.I)
ITEM_SUFFIX = re.compile(r"\s+(?:chat|conversation|thread|app|window)$", re.I)
FAILURE = (
    "Could not highlight a unique visible match on the current screen. Bring it into view and say its exact label."
)
SUCCESS = "Highlighted the matching control."
DURATION_MS = 6000


def normalize(text):
    return " ".join(text.casefold().split())


def parse(text, *, read_only=True):
    command = PREFIX.sub("", text.strip())
    match = REQUEST.match(command)
    if match is None:
        return None
    label = command[match.end() :].strip(" \t,:;.!?—–-")
    if normalize(match.group()) == "where is" and label and not CONTROL_SUFFIX.search(label):
        return None
    if normalize(match.group()) == "show me where":
        label = re.sub(r"\s+is$", "", label, flags=re.I)
    # Spoken control role and article are optional; preserve the complete
    # label as a first candidate in case either is part of the actual name.
    candidates = [normalize(label)]
    article = r"^(?:the|a|my)\s+" if read_only else r"^(?:the|a)\s+"
    shorter = re.sub(article, "", label, flags=re.I)
    candidates.append(normalize(shorter))
    suffix = ITEM_SUFFIX if read_only and ITEM_SUFFIX.search(shorter) else CONTROL_SUFFIX
    shorter = suffix.sub("", shorter)
    candidates.append(normalize(shorter))
    return tuple(dict.fromkeys(candidates))


def matches(text):
    return isinstance(text, str) and parse(text) is not None


def active_window(api, *, missing=None):
    found = []
    frame_roles = roles(api, *FRAME_ROLES)
    if not frame_roles:
        return None
    # A complete empty scan is meaningful only when all providers responded
    # within the same short compositor snapshot.
    deadline = time.monotonic() + 0.3 if missing is not None else None
    visited = 0
    for app in children(api.Registry.getDesktop(0), MAX_APPS):
        if deadline is not None and time.monotonic() >= deadline:
            return None
        for window in children(app, MAX_WINDOWS):
            visited += 1
            if deadline is not None and (visited > MAX_WINDOWS or time.monotonic() >= deadline):
                return None
            if window.getRole() not in frame_roles:
                continue
            if deadline is not None:
                state = window.getState()
                if state.contains(api.STATE_DEFUNCT):
                    return None
                if not state.contains(api.STATE_ACTIVE):
                    continue
                if not all(state.contains(getattr(api, name)) for name in VISIBLE_STATES):
                    return None
            elif not has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")):
                continue
            if len(found) == 1:
                return None
            found.append((app, window))
    if not found:
        if deadline is not None and time.monotonic() < deadline:
            missing.append(None)
        return None
    app, window = found[0]
    app_name = app.name
    if not app_name or SECURE_APP.search(app_name):
        return None
    pid = window.get_process_id()
    if pid <= 1 or app.get_process_id() != pid:
        return None
    if not warm_renderer(
        app_name,
        window,
        pid,
        is_active=lambda: (
            (deadline is None or time.monotonic() < deadline)
            and has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE"))
        ),
    ):
        return None
    return window, pid


class NoAccessibleMatch(Exception):
    """A completed scan found no matching control in a verified window."""

    def __init__(self, window):
        super().__init__("No accessible control matched.")
        self.window = window


def find_control(api, labels, *, missing=None, read_only=False):
    active = active_window(api, missing=missing) if missing is not None else active_window(api)
    if active is None:
        return None
    window, pid = active
    eligible = roles(api, *CONTROL_ROLES)
    passive = roles(api, *READ_ONLY_ROLES) if read_only else set()
    blocked = roles(api, *BLOCKED_ROLES)
    pending = [(window, 0, frozenset())]
    hits = {label: [] for label in labels}
    visited = 0
    excluded = False
    while pending:
        node, depth, nested_labels = pending.pop()
        visited += 1
        if visited > MAX_NODES or depth > MAX_DEPTH:
            return None
        if not has_states(node, api, VISIBLE_STATES):
            continue
        role = node.getRole()
        if role in blocked:
            excluded = True
            continue
        if role in eligible or role in passive:
            if secure_attributes(node):
                excluded = True
            elif node.get_process_id() == pid:
                sensitive = role in passive or has_states(node, api, ("STATE_SENSITIVE",))
                if sensitive or missing is not None:
                    label = node.name
                    if label and not SECURE_VALUE.search(label):
                        normalized = normalize(label)
                        if normalized in hits:
                            if sensitive and (role not in passive or normalized not in nested_labels):
                                hits[normalized].append(node)
                                nested_labels = nested_labels | {normalized}
                            elif not sensitive:
                                excluded = True
        pending.extend(
            (child, depth + 1, nested_labels) for child in children(node, min(MAX_NODES, MAX_NODES - visited + 1))
        )
    # Prefer an exact full label before considering optional articles/roles.
    for label in labels:
        if hits[label]:
            return (window, hits[label][0], pid) if len(hits[label]) == 1 else None
    if missing is not None and not excluded:
        missing.append(pid)
    return None


def bounds(rect):
    result = (rect.x, rect.y, rect.width, rect.height)
    if not all(type(value) is int for value in result) or result[2] <= 0 or result[3] <= 0:
        raise ValueError("Invalid accessibility rectangle")
    return result


def contains(parent, child, tolerance=0):
    px, py, pw, ph = parent
    cx, cy, cw, ch = child
    return (
        px - tolerance <= cx
        and py - tolerance <= cy
        and cx + cw <= px + pw + tolerance
        and cy + ch <= py + ph + tolerance
    )


def active_compositor_window(timeout=2):
    run = subprocess.run(
        ["/usr/bin/hyprctl", "activewindow", "-j"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    window = json.loads(run.stdout)
    if not isinstance(window, dict):
        raise ValueError("Invalid compositor window")
    return window


def window_bounds(window, pid):
    if (
        window.get("pid") != pid
        or window.get("hidden")
        or window.get("mapped") is False
        or any(SECURE_APP.search(str(window.get(key, ""))) for key in ("class", "initialClass"))
    ):
        raise ValueError("The active compositor window changed")
    rect = (*window["at"], *window["size"])
    if len(rect) != 4 or not all(type(value) is int for value in rect) or min(rect[2:]) < 1:
        raise ValueError("Invalid compositor rectangle")
    return rect


def hyprland_window(pid):
    return window_bounds(active_compositor_window(), pid)


def target_rect(api, target, wayland):
    window, node, pid = target
    if not has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")):
        raise ValueError("The accessible window is no longer active")
    required = (
        VISIBLE_STATES if node.getRole() in roles(api, *READ_ONLY_ROLES) else (*VISIBLE_STATES, "STATE_SENSITIVE")
    )
    if not has_states(node, api, required):
        raise ValueError("The control is no longer visible")
    if wayland:
        # Wayland prohibits global coordinates through the toolkit. Anchor
        # window-relative AT-SPI extents to the verified Hyprland window.
        outer = hyprland_window(pid)
        root = bounds(window.queryComponent().getExtents(api.WINDOW_COORDS))
        control = bounds(node.queryComponent().getExtents(api.WINDOW_COORDS))
        if any(abs(a - b) > 12 for a, b in zip(root, (0, 0, *outer[2:]))):
            raise ValueError("Accessibility and compositor geometry disagree")
        rect = (outer[0] + control[0], outer[1] + control[1], *control[2:])
    else:
        outer = bounds(window.queryComponent().getExtents(api.DESKTOP_COORDS))
        rect = bounds(node.queryComponent().getExtents(api.DESKTOP_COORDS))
    if not contains(outer, rect, 2):
        raise ValueError("The control is outside its active window")
    return rect


def locate(text, *, strict_fallback=False):
    """Resolve a unique visible control to GTK logical coordinates and a short-lived anchor."""
    labels = safe_labels(text)
    if labels is None:
        return None
    try:
        import pyatspi

        wayland = bool(os.environ.get("WAYLAND_DISPLAY"))
        start = time.monotonic()
        before = active_compositor_window(timeout=0.15) if strict_fallback and wayland else None
        if strict_fallback and before is not None:
            scanned = []
            target = find_control(pyatspi, labels, missing=scanned, read_only=True)
            if target is None and scanned:
                after = active_compositor_window(timeout=0.15)
                if scanned[0] is None:
                    # With no AX frame, require the full Hyprland foreground
                    # eligibility checks before considering a visual target.
                    from gestures import _window_snapshot

                    if _window_snapshot(before) == _window_snapshot(after) and time.monotonic() - start <= 0.6:
                        raise NoAccessibleMatch(after)
                    return None
                if all(
                    before.get(key) == after.get(key)
                    for key in ("address", "pid", "monitor", "workspace", "at", "size", "title")
                ):
                    window_bounds(after, scanned[0])
                    raise NoAccessibleMatch(after)
        else:
            target = find_control(pyatspi, labels, read_only=True)
        if target is None:
            return None
        _, _, pid = target
        if wayland and before is None:
            before = active_compositor_window()
        rect = target_rect(pyatspi, target, wayland)
        anchor = {"rect": list(rect), "pid": pid, "observed_at": time.monotonic()}
        if wayland:
            after = active_compositor_window()
            for key in ("address", "pid", "monitor", "workspace", "at", "size", "title"):
                if before.get(key) != after.get(key):
                    return None
            address = after.get("address")
            if not isinstance(address, str) or not re.fullmatch(r"0x[0-9a-f]+", address):
                return None
            anchor["window"] = address
            anchor["outer"] = list(window_bounds(after, pid))
            anchor.update(anchor_view(after))
            workspace = after.get("workspace")
            if isinstance(workspace, dict) and type(workspace.get("id")) is int:
                anchor["workspace"] = workspace["id"]
        return anchor
    except NoAccessibleMatch:
        raise
    except Exception:
        return None


def anchor_matches(anchor, window):
    """Check that a Hyprland annotation still points into the same on-screen window."""
    try:
        if window.get("address") != anchor["window"] or window.get("pid") != anchor["pid"]:
            return False
        if "workspace" in anchor and window.get("workspace", {}).get("id") != anchor["workspace"]:
            return False
        view = anchor_view(window)
        if any(key in anchor and anchor[key] != view.get(key) for key in ("monitor", "title_hash")):
            return False
        return list(window_bounds(window, anchor["pid"])) == anchor["outer"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return False


def anchor_view(window):
    """Track view changes without retaining the window title."""
    view = {}
    if type(window.get("monitor")) is int:
        view["monitor"] = window["monitor"]
    if isinstance(window.get("title"), str):
        view["title_hash"] = hashlib.sha256(window["title"].encode("utf-8", errors="replace")).hexdigest()
    return view


def display_outline(api, target):
    import cairo
    import gi
    from ink import passive_input_region

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    from gi.repository import Gdk, GLib, Gtk

    display = Gdk.Display.get_default()
    if display is None:
        return False
    wayland = "wayland" in display.__gtype__.name.casefold()
    rect = target_rect(api, target, wayland)
    monitor = display.get_monitor_at_point(rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
    if monitor is None:
        return False
    geometry = bounds(monitor.get_geometry())
    if not contains(geometry, rect):
        return False
    mx, my, mw, mh = geometry

    surface = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
    surface.set_title("Freefall annotation")
    surface.set_decorated(False)
    surface.set_accept_focus(False)
    surface.set_focus_on_map(False)
    surface.set_skip_taskbar_hint(True)
    surface.set_skip_pager_hint(True)
    surface.set_app_paintable(True)
    visual = surface.get_screen().get_rgba_visual()
    if visual is None:
        return False
    surface.set_visual(visual)

    if wayland:
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell

        if not GtkLayerShell.is_supported():
            return False
        GtkLayerShell.init_for_window(surface)
        GtkLayerShell.set_namespace(surface, "freefall-annotation")
        GtkLayerShell.set_layer(surface, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_monitor(surface, monitor)
        for edge in (
            GtkLayerShell.Edge.TOP,
            GtkLayerShell.Edge.BOTTOM,
            GtkLayerShell.Edge.LEFT,
            GtkLayerShell.Edge.RIGHT,
        ):
            GtkLayerShell.set_anchor(surface, edge, True)
        GtkLayerShell.set_exclusive_zone(surface, -1)
        GtkLayerShell.set_keyboard_mode(surface, GtkLayerShell.KeyboardMode.NONE)
    else:
        if not surface.get_screen().is_composited():
            # A fullscreen RGBA window on uncomposited X11 would obscure
            # the desktop. Fail safely rather than blanking the screen.
            return False
        surface.set_type_hint(Gdk.WindowTypeHint.NOTIFICATION)
        surface.set_keep_above(True)
        surface.move(mx, my)
    surface.set_default_size(mw, mh)

    def passthrough(window, *_event):
        window.get_window().input_shape_combine_region(passive_input_region(cairo, wayland), 0, 0)
        return False

    def draw(_widget, cr):
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.restore()
        x, y, width, height = rect
        left = max(6, x - mx - 7)
        top = max(6, y - my - 7)
        right = min(mw - 6, x - mx + width + 7)
        bottom = min(mh - 6, y - my + height + 7)
        radius = min(12, (right - left) / 2, (bottom - top) / 2)
        if radius <= 0:
            return False
        # A slightly irregular rounded stroke and an arrow make the
        # annotation readable against both dark and light desktop content.
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(left + radius, top)
        cr.curve_to(left + radius, top - 1, right - radius, top + 1, right - radius, top)
        cr.curve_to(right, top, right + 1, top, right, top + radius)
        cr.line_to(right, bottom - radius)
        cr.curve_to(right + 1, bottom, right, bottom, right - radius, bottom)
        cr.line_to(left + radius, bottom)
        cr.curve_to(left, bottom, left, bottom - 1, left, bottom - radius)
        cr.line_to(left, top + radius)
        cr.curve_to(left, top, left, top, left + radius, top)
        cr.close_path()
        middle = (left + right) / 2
        direction = 1 if top >= 45 else -1
        arrow_tip = top - 3 if direction == 1 else bottom + 3
        arrow_tail = arrow_tip - direction * 30
        if 7 <= arrow_tail <= mh - 7:
            cr.move_to(middle, arrow_tail)
            cr.curve_to(
                middle + 6, arrow_tail + direction * 10, middle - 2, arrow_tip - direction * 6, middle, arrow_tip
            )
            cr.move_to(middle - 8, arrow_tip - direction * 10)
            cr.line_to(middle, arrow_tip)
            cr.line_to(middle + 8, arrow_tip - direction * 10)
        cr.set_source_rgba(0x2A / 255, 0x2A / 255, 0x2A / 255, 0.95)
        cr.set_line_width(7)
        cr.stroke_preserve()
        cr.set_source_rgb(0xF2 / 255, 0xF2 / 255, 0xF2 / 255)
        cr.set_line_width(3.5)
        cr.stroke()
        return False

    surface.connect("realize", passthrough)
    surface.connect("map-event", passthrough)
    surface.connect("draw", draw)
    surface.show_all()
    passthrough(surface)
    if not wayland:
        surface.move(mx, my)

    def expire():
        Gtk.main_quit()
        return False

    def monitor_target():
        try:
            if target_rect(api, target, wayland) == rect:
                return True
        except Exception:
            pass
        Gtk.main_quit()
        return False

    GLib.timeout_add(DURATION_MS, expire)
    GLib.timeout_add(500, monitor_target)
    Gtk.main()
    surface.destroy()
    return True


def safe_labels(text):
    if not isinstance(text, str):
        return None
    labels = parse(text)
    if labels is None:
        return None
    if not labels[0] or len(labels[0]) > 100 or SECURE_VALUE.search(labels[0]):
        return None
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in text):
        return None
    return labels


def show(text):
    if not matches(text):
        return None
    labels = safe_labels(text)
    if not labels:
        return FAILURE
    try:
        import pyatspi

        target = find_control(pyatspi, labels, read_only=True)
        if target is not None and display_outline(pyatspi, target):
            return SUCCESS
    except Exception:
        pass
    return FAILURE


CLICK_BLOCKED = re.compile(
    r"\b(?:delete|erase|remove|uninstall|format|wipe|destroy|shutdown|reboot|send|post|publish|"
    r"submit|buy|purchase|pay|transfer|checkout|order|password|passcode|credentials|secret|"
    r"terminal|shell|command line|sudo|authorize|approve|confirm|accept|install|login|"
    r"sign in|log in|authenticate|allow|agree)\b",
    re.I,
)
CLICK_BLOCKED_APP = re.compile(r"wallet|authenticator|seahorse|codex|yakuake", re.I)
CLICK_ROLES = ("ROLE_PUSH_BUTTON", "ROLE_PAGE_TAB", "ROLE_MENU", "ROLE_MENU_ITEM")
SAFE_LABELS = {
    "play",
    "pause",
    "play/pause",
    "previous",
    "next",
    "previous track",
    "next track",
    "back",
    "forward",
    "home",
    "library",
    "search",
    "browse",
    "help",
    "menu",
    "view",
    "history",
    "zoom in",
    "zoom out",
}
CALCULATOR_DIGITS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
CALCULATOR_ALIASES = {
    **{word: str(index) for index, word in enumerate(CALCULATOR_DIGITS)},
    **{str(index): word for index, word in enumerate(CALCULATOR_DIGITS)},
}
CALCULATOR_KEYS = CALCULATOR_ALIASES.keys()
CLICK_REQUEST = re.compile(
    r"^(?:in\s+(?:the\s+)?(?P<leading>[^,;.!?]{1,70}?)[,\s]+)?"
    r"click\s+(?:on\s+)?(?P<label>.+?)"
    r"(?:\s+in\s+(?:the\s+)?(?P<trailing>[^,;.!?]{1,70}))?$",
    re.I,
)
CLICK_ERROR = "Could not safely click a unique visible control. Focus the requested app and try its exact label."


def compositor_identity(pid):
    run = subprocess.run(
        ["/usr/bin/hyprctl", "activewindow", "-j"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=2,
        check=True,
    )
    window = json.loads(run.stdout)
    names = (window.get("class", ""), window.get("initialClass", ""))
    if (
        window.get("pid") != pid
        or window.get("hidden")
        or window.get("mapped") is False
        or not any(names)
        or any(SECURE_APP.search(name) or CLICK_BLOCKED_APP.search(name) for name in names)
    ):
        raise ValueError("The active compositor window changed or is protected")
    return names, window.get("address")


def app_matches_click(requested, names):
    if not requested or normalize(requested) in {"app", "current app", "active app", "this app"}:
        return True
    requested = re.sub(r"\s+(?:app|application|window)$", "", normalize(requested))
    key = re.sub(r"[^a-z0-9]", "", requested)
    return bool(key) and any(
        re.sub(r"[^a-z0-9]", "", part.casefold()) in {key, "gnome" + key, "kde" + key}
        for name in names
        for part in (name, *name.split("."))
    )


def click(text, report):
    """Attempt one explicitly named, harmless accessible action; never retry an attempted action."""
    command = PREFIX.sub("", text.strip()).rstrip(" .!?")
    match = CLICK_REQUEST.fullmatch(command)
    if not match:
        return False

    def refuse():
        report("error", CLICK_ERROR)
        return True

    label = match["label"]
    requested = match["leading"] or match["trailing"]
    if (
        match["leading"]
        and match["trailing"]
        or len(label) > 100
        or CLICK_BLOCKED.search(command)
        or SECURE_VALUE.search(command)
        or (requested and (SECURE_APP.search(requested) or CLICK_BLOCKED_APP.search(requested)))
        or any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in text)
    ):
        return refuse()
    labels = parse("highlight " + label, read_only=False)
    # Unknown labels require the review-capable hosted route. Only a small
    # allowlist of actions may be executed immediately through accessibility.
    if not any(candidate in SAFE_LABELS or candidate in CALCULATOR_KEYS for candidate in labels):
        return False
    try:
        import pyatspi
    except ImportError:
        return False

    try:
        digit = next((name for name in labels if name in CALCULATOR_KEYS), None)
        if digit is not None:
            active = active_window(pyatspi)
            if active is None:
                return refuse()
            _, calculator_pid = active
            calculator_identity = compositor_identity(calculator_pid)
            if not app_matches_click("calculator", calculator_identity[0]):
                return refuse()
            # Exact spoken labels retain precedence. A duplicate exact
            # label fails closed inside find_control instead of trying its
            # alternate spelling.
            labels = (*labels, CALCULATOR_ALIASES[digit])
        target = find_control(pyatspi, labels)
        if target is None:
            return refuse()
        window, node, pid = target
        identity = compositor_identity(pid)
        names, _ = identity
        if digit is not None and (pid != calculator_pid or identity != calculator_identity):
            return refuse()
        if not app_matches_click(requested, names):
            return refuse()
        actual = normalize(node.name)
        if actual not in SAFE_LABELS and not (actual in CALCULATOR_KEYS and app_matches_click("calculator", names)):
            return refuse()
        if node.getRole() not in roles(pyatspi, *CLICK_ROLES) or secure_attributes(window) or secure_attributes(node):
            return refuse()
        action = node.queryAction()
        candidates = [
            index for index in range(action.nActions) if normalize(action.getName(index)) in {"click", "press"}
        ]
        if len(candidates) != 1:
            return refuse()
        # Resolve again because queries and focus changes can race. A different
        # node, window, process or compositor identity invalidates the request.
        if find_control(pyatspi, labels) != target or compositor_identity(pid) != identity:
            return refuse()
        if (
            normalize(node.name) != actual
            or node.getRole() not in roles(pyatspi, *CLICK_ROLES)
            or not has_states(node, pyatspi, (*VISIBLE_STATES, "STATE_SENSITIVE"))
            or secure_attributes(node)
        ):
            return refuse()
        if not action.doAction(candidates[0]):
            return refuse()
    except Exception:
        return refuse()
    report("done", "Clicked the matching control.")
    return True
