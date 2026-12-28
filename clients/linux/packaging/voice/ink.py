"""Temporary screen ink. The supervisor owns its windows and its in-memory clipboard."""

from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
import math
import re
import subprocess
import time
import unicodedata


COLORS = {
    "blue": (0.48, 0.82, 1.0),
    "green": (0.47, 0.92, 0.71),
    "yellow": (1.0, 0.84, 0.36),
    "orange": (1.0, 0.65, 0.38),
    "pink": (1.0, 0.60, 0.77),
    "red": (1.0, 0.48, 0.50),
    "white": (0.96, 0.98, 1.0),
}
MAX_MARKS_PER_DISPLAY = 48
MAX_POINTS = 768
MAX_TEXT = 180
EDIT_SECONDS = 45
INK_SECONDS = 90
CALLOUT_SECONDS = 20
ANCHOR_MAX_AGE = 2.0
MODES = ("select", "pen", "marker", "erase")
COMMANDS = {
    "edit annotations": "edit",
    "finish annotations": "done",
    "finish editing annotations": "done",
    "stop editing annotations": "done",
    "clear annotations": "clear",
    "erase all annotations": "clear",
    "clear the drawing": "clear",
    "clear the screen annotations": "clear",
    "undo the last annotation": "undo",
    "undo the last drawing": "undo",
    "copy annotation": "copy",
    "cut annotation": "cut",
    "paste annotation": "paste",
    "erase annotation": "delete",
    "delete annotation": "delete",
}
TOOLBAR_CSS = b"""
.freefall-ink-tool {
    min-width: 0;
    min-height: 0;
    margin: 2px;
    padding: 0 3px;
    font: 500 11px Sans;
    border-radius: 9px;
    border: 0;
    color: #f6faff;
    background: transparent;
    box-shadow: none;
    text-shadow: none;
}
.freefall-ink-tool:hover, .freefall-ink-tool.active { background: #264557; }
.freefall-ink-tool.done { color: #0a202d; background: #9ad8f5; }
.freefall-ink-tool.done:hover { background: #c6ecfe; }
.freefall-ink-tool:disabled { color: #8b9aa7; }
"""
TOOL_PREFIX = re.compile(r"^(?:(?:please|(?:can|could|would)\s+you)[\s,:]+)+", re.I)
LABEL_REQUEST = re.compile(
    r"^(?:(?:add|show|put) (?:a |an )?(?:screen )?(?:label|annotation|callout|speech bubble|note)"
    r"(?: (?:saying|that says))?"
    r"|annotate (?:this|the) (?:screen|display) (?:with|saying))\s*[:,]?\s+(.+)$",
    re.I | re.S,
)
ANCHORED_LABEL = re.compile(r"^label (?:the )?(.{1,100}?)\s*:\s+(.+)$", re.I | re.S)
SPOKEN_LABEL = re.compile(r"^label (?:the )?(.{1,100}?) (?:with|saying) (.+)$", re.I | re.S)
ANCHORED_BUBBLE = re.compile(
    r"^(?:add|show|put) (?:a |an )?(?:screen )?(?:label|annotation|callout|speech bubble|note)"
    r" (?:by|next to|near) (.{1,125}?)[.,]?\s+(?:saying|that says)\s+(.+)$",
    re.I | re.S,
)
SHOW_WHERE = re.compile(r"^show me where (.{1,100}?) is$", re.I)
SHAPE_REQUEST = re.compile(
    r"^(?:(?:draw|put) (?:a |an )?(?:(?P<color>blue|green|yellow|orange|pink|red|white) )?"
    r"(?P<shape>circle|box|rectangle|arrow|underline) (?:around|over|to|at|under|below|on|in) "
    r"|(?P<verb>circle|box|underline|highlight) )(?P<subject>.+)$"
)
REGIONS = {
    "top left": (0.16, 0.16),
    "top": (0.5, 0.16),
    "top right": (0.84, 0.16),
    "left": (0.16, 0.5),
    "right": (0.84, 0.5),
    "bottom left": (0.16, 0.84),
    "bottom": (0.5, 0.84),
    "bottom right": (0.84, 0.84),
    "center": (0.5, 0.5),
    "middle": (0.5, 0.5),
}
SHAPES = {"circle", "box", "arrow", "underline", "highlight"}
EDITOR_TOOL = re.compile(
    r"^(?:draw with (?:the |a )?(?:annotation )?|use (?:the )?annotation )(pen|marker|eraser|select)$"
)
DISPLAY_SUFFIX = re.compile(r"\s+on (?:display|monitor)\s+(\d{1,2})$")


def clean_text(text):
    if not isinstance(text, str):
        raise ValueError("Give the annotation a short label.")
    text = unicodedata.normalize("NFC", text).strip()
    if len(text) > MAX_TEXT or not text or len(text.splitlines()) > 4:
        raise ValueError("Use a label up to 180 characters and four lines.")
    if any(ch != "\n" and unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for ch in text):
        raise ValueError("Use plain text for annotation labels.")
    return text


def _annotation_anchor(text, locate_visual, *, spoken_point=False):
    import point

    if locate_visual is None:
        return point.locate(text)
    try:
        return point.locate(text, strict_fallback=True)
    except point.NoAccessibleMatch as missing:
        labels = point.safe_labels(text)
        if labels:
            subject = labels[-1] if spoken_point else labels[0].removeprefix("the ").removeprefix("a ")
            anchor = locate_visual(subject)
            if anchor and point.anchor_matches(anchor, missing.window):
                return {**anchor, **point.anchor_view(missing.window)}
    return None


def _control_anchor(subject, locate_visual=None):
    anchor = _annotation_anchor("highlight " + subject, locate_visual)
    if anchor is None:
        raise ValueError("I couldn't find a unique visible control for that annotation.")
    return anchor


def _label_content(text):
    text = text.strip()
    # Speech transcription may put sentence punctuation outside the quoting.
    quoted = text.rstrip(".!?").rstrip()
    if len(quoted) >= 2 and (quoted[0], quoted[-1]) in {('"', '"'), ("“", "”"), ("'", "'"), ("‘", "’")}:
        text = quoted[1:-1]
    return clean_text(text)


def _label_target(subject):
    subject = subject.strip().rstrip(" .,!?")
    match = DISPLAY_SUFFIX.search(subject.casefold())
    if match:
        return subject[: match.start()], {"display": int(match[1])}
    return subject, {}


def prepare(text, *, locate_visual=None):
    """Parse explicit annotation requests without importing GTK in the action worker."""
    if not isinstance(text, str) or len(text) > 400:
        return None
    text = TOOL_PREFIX.sub("", text.strip())
    normalized = " ".join(text.casefold().rstrip(" .!?").split())
    if match := (ANCHORED_LABEL.fullmatch(text) or SPOKEN_LABEL.fullmatch(text) or ANCHORED_BUBBLE.fullmatch(text)):
        content = _label_content(match[2])
        subject, display = _label_target(match[1])
        if re.fullmatch(r"(?:the|a)\s+.+", subject, re.I):
            subject = subject.split(maxsplit=1)[1]
        return {"op": "callout", "text": content, "anchor": _control_anchor(subject, locate_visual), **display}
    if match := LABEL_REQUEST.fullmatch(text):
        return {"op": "callout", "text": _label_content(match[1])}

    display = {}
    if match := DISPLAY_SUFFIX.search(normalized):
        display = {"display": int(match[1])}
        normalized = normalized[: match.start()]
    if normalized in COMMANDS:
        return {"op": COMMANDS[normalized], **display}
    if re.fullmatch(r"(?:draw|start drawing) on (?:(?:the|my) )?screen", normalized):
        return {"op": "edit", "mode": "pen", **display}
    if match := SHOW_WHERE.fullmatch(normalized):
        return {"op": "outline", "anchor": _control_anchor(match[1], locate_visual), **display}
    if match := SHAPE_REQUEST.fullmatch(normalized):
        kind = match["shape"] or match["verb"]
        kind = "box" if kind == "rectangle" else kind
        subject = match["subject"].removeprefix("the ").replace("-", " ")
        region = re.fullmatch(
            r"((?:(?:top|bottom|upper|lower) )?(?:left|right)|top|bottom|center|centre|middle)"
            r"(?: (?:corner|side|edge))? (?:of|on|in) (?:(?:the|my) )?(?:screen|display)",
            subject,
        )
        position = region[1] if region else subject if subject in {"center", "centre", "middle"} else None
        if position:
            position = position.replace("centre", "center").replace("upper ", "top ").replace("lower ", "bottom ")
        if position is None and kind == "highlight":
            # Leave existing aliases and their error behavior with prepare_point.
            return None
        target = {"region": position} if position else {"anchor": _control_anchor(match["subject"], locate_visual)}
        return {"op": "shape", "shape": kind, "color": match["color"] or "blue", **target, **display}
    if match := EDITOR_TOOL.fullmatch(normalized):
        mode = "erase" if match[1] == "eraser" else match[1]
        return {"op": "edit", "mode": mode, **display}
    if match := re.fullmatch(r"select annotation (\d{1,6})", normalized):
        return {"op": "select", "id": int(match[1]), **display}
    if match := re.fullmatch(r"move annotation (left|right|up|down)(?: (?:by )?(\d{1,3})(?: pixels?)?)?", normalized):
        distance = int(match[2] or "32")
        x_dir, y_dir = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}[match[1]]
        return {"op": "move", "dx": distance * x_dir, "dy": distance * y_dir, **display}
    if match := re.fullmatch(r"resize annotation to (\d{1,3}) *(?:%|percent)", normalized):
        return {"op": "resize", "factor": int(match[1]) / 100, **display}
    if match := re.fullmatch(r"set annotation (?:pointer )?angle to (-?\d{1,3})(?: degrees?)?", normalized):
        return {"op": "angle", "angle": int(match[1]), **display}
    if match := re.fullmatch(r"set annotation color to (\w+)", normalized):
        if match[1] not in COLORS:
            raise ValueError("Choose blue, green, yellow, orange, pink, red, or white.")
        return {"op": "color", "color": match[1], **display}
    if normalized in {"add a label", "add an annotation", "add a callout"}:
        raise ValueError("Say “Add a label saying…” and give the label text.")
    return None


def prepare_point(text, *, locate_visual=None):
    """Bridge the existing point-to-control grammar to the session's retained layer."""
    from point import FAILURE, matches

    if not matches(text):
        return None
    anchor = _annotation_anchor(text, locate_visual, spoken_point=True)
    if anchor is None:
        raise ValueError(FAILURE)
    return {"op": "outline", "anchor": anchor}


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    w: float
    h: float

    @property
    def right(self):
        return self.x + self.w

    @property
    def bottom(self):
        return self.y + self.h

    @property
    def center(self):
        return (self.x + self.w / 2, self.y + self.h / 2)

    def contains(self, x, y):
        return self.x <= x < self.right and self.y <= y < self.bottom

    def contains_box(self, other):
        return self.x <= other.x and other.right <= self.right and self.y <= other.y and other.bottom <= self.bottom

    def pad(self, amount):
        return Box(self.x - amount, self.y - amount, self.w + amount * 2, self.h + amount * 2)

    def overlaps(self, other):
        return self.x < other.right and other.x < self.right and self.y < other.bottom and other.y < self.bottom

    def clamp(self, width, height, margin=6):
        max_width = max(1, width - 2 * margin)
        max_height = max(1, height - 2 * margin)
        w, h = min(self.w, max_width), min(self.h, max_height)
        x = max(margin, min(self.x, width - margin - w))
        y = max(margin, min(self.y, height - margin - h))
        return Box(x, y, w, h)


def place_callout(width, height, label_size, target=None, *, occupied=()):
    """Prefer positions adjacent to the subject and refuse to cover it."""
    w, h = label_size
    w = min(w, width - 24)
    h = min(h, height - 24)
    if w < 56 or h < 28:
        raise ValueError("This display is too small for a callout.")

    def available(box):
        return not any(box.overlaps(other.pad(12)) for other in occupied)

    if target is None:
        box = Box(width - w - 20, height - h - 24, w, h).clamp(width, height, 12)
        for _ in range(len(occupied) + 1):
            conflicts = [other for other in occupied if box.overlaps(other.pad(12))]
            if not conflicts:
                return box
            y = min(other.y for other in conflicts) - h - 12
            if y < 12:
                break
            box = replace(box, y=y)
        raise ValueError("There isn't enough room for another label on this display.")
    x, y = target.center
    positions = (
        Box(target.right + 18, y - h / 2, w, h),
        Box(x - w / 2, target.bottom + 18, w, h),
        Box(target.x - w - 18, y - h / 2, w, h),
        Box(x - w / 2, target.y - h - 18, w, h),
    )
    for position in positions:
        clamped = position.clamp(width, height, 12)
        if not clamped.overlaps(target.pad(8)) and available(clamped):
            return clamped
    raise ValueError("There isn't enough room to label that control without covering it.")


@dataclass(frozen=True)
class Mark:
    number: int
    kind: str
    box: Box
    color: str
    expires: float
    text: str = ""
    points: tuple[tuple[float, float], ...] = ()
    anchor: dict | None = None
    target: Box | None = None
    angle: float | None = None
    width: float = 3.2

    def transform(self, box):
        sx, sy = box.w / self.box.w, box.h / self.box.h
        points = tuple((box.x + (x - self.box.x) * sx, box.y + (y - self.box.y) * sy) for x, y in self.points)
        return replace(self, box=box, points=points)


def make_stroke(number, points, color, mode, expiry, width, height):
    if not points:
        raise ValueError("No annotation stroke was drawn.")
    points = tuple((max(4, min(x, width - 4)), max(4, min(y, height - 4))) for x, y in points[:MAX_POINTS])
    xs, ys = zip(*points)
    box = Box(min(xs), min(ys), max(1, max(xs) - min(xs)), max(1, max(ys) - min(ys)))
    return Mark(number, mode, box, color, expiry, points=points, width=16 if mode == "marker" else 3.2)


def numeric(value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError("That annotation value is out of range.")
    return value


@lru_cache(maxsize=1)
def gtk_modules():
    import cairo
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("Gdk", "3.0")
    gi.require_version("Pango", "1.0")
    gi.require_version("PangoCairo", "1.0")
    from gi.repository import Gdk, GLib, Gtk, Pango, PangoCairo

    try:
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import GtkLayerShell
    except (ImportError, ValueError):
        GtkLayerShell = None
    return cairo, Gdk, GLib, Gtk, Pango, PangoCairo, GtkLayerShell


def rounded(cr, box, radius):
    r = min(radius, box.w / 2, box.h / 2)
    cr.new_sub_path()
    cr.arc(box.right - r, box.y + r, r, -math.pi / 2, 0)
    cr.arc(box.right - r, box.bottom - r, r, 0, math.pi / 2)
    cr.arc(box.x + r, box.bottom - r, r, math.pi / 2, math.pi)
    cr.arc(box.x + r, box.y + r, r, math.pi, math.pi * 1.5)
    cr.close_path()


def text_layout(widget, pango, content, width, *, pixels=14, lines=4):
    layout = widget.create_pango_layout(content)
    font = pango.FontDescription("Sans Medium")
    font.set_absolute_size(pixels * pango.SCALE)
    layout.set_font_description(font)
    layout.set_width(max(1, int(width)) * pango.SCALE)
    layout.set_height(-lines)
    layout.set_wrap(pango.WrapMode.WORD_CHAR)
    layout.set_ellipsize(pango.EllipsizeMode.END)
    return layout


def display_key(monitor):
    bounds = monitor.get_geometry()
    return (bounds.x, bounds.y, bounds.width, bounds.height, monitor.get_scale_factor(), monitor)


def passive_input_region(cairo, wayland):
    region = cairo.Region()
    if wayland:
        # GDK can translate an empty Cairo region to a null Wayland
        # input region, which means the entire surface takes input.
        # Wayland intersects the explicit region with surface bounds.
        region.union(cairo.RectangleInt(-2, -2, 1, 1))
    return region


class Layer:
    """A lazily initialized scene, used only from the supervisor's main thread."""

    def __init__(self, *, clock=time.monotonic):
        self.clock = clock
        self.display = None
        self.surfaces = {}
        self.selected = None
        self.clipboard = None
        self.next_number = 1
        self.hidden = 0
        self.timer = 0
        self.next_anchor_check = 0

    def _display(self):
        if self.display is not None:
            return self.display
        try:
            cairo, Gdk, GLib, Gtk, Pango, PangoCairo, layer_shell = gtk_modules()
        except (ImportError, ValueError) as exc:
            raise ValueError("Screen annotations require the GTK drawing libraries.") from exc
        display = Gdk.Display.get_default()
        if display is None:
            raise ValueError("Screen annotations require a graphical session.")
        self.wayland = "wayland" in display.__gtype__.name.casefold()
        if self.wayland and (layer_shell is None or not layer_shell.is_supported()):
            raise ValueError("This Wayland compositor does not support click-through annotation layers.")
        if not self.wayland and (
            not display.get_default_screen().is_composited() or not display.supports_input_shapes()
        ):
            raise ValueError("This X11 session cannot show transparent click-through annotations.")
        self.display = display
        return display

    def _monitors(self):
        display = self._display()
        monitors = [display.get_monitor(index) for index in range(display.get_n_monitors())]
        return sorted(
            (monitor for monitor in monitors if monitor is not None), key=lambda monitor: display_key(monitor)[:4]
        )

    def _surface(self, monitor):
        key = display_key(monitor)
        if key not in self.surfaces:
            self.surfaces[key] = Surface(self, monitor, key)
        return self.surfaces[key]

    def _bind_anchor(self, anchor):
        if not isinstance(anchor, dict):
            raise ValueError("Missing verified annotation target.")
        observed = numeric(anchor.get("observed_at"), 0, self.clock())
        if self.clock() - observed > ANCHOR_MAX_AGE:
            raise ValueError("The target is stale. Ask me to look again.")
        rect = anchor.get("rect")
        if not isinstance(rect, list) or len(rect) != 4 or any(type(n) is not int for n in rect):
            raise ValueError("The annotation target had invalid screen coordinates.")
        x, y, width, height = rect
        if min(width, height) < 1:
            raise ValueError("The annotation target had no visible area.")
        display = self._display()
        if self.wayland:
            if not self._anchor_ok(anchor, self._focused()):
                raise ValueError("The active window changed before I could annotate it.")
            if not Box(*anchor["outer"]).pad(2).contains_box(Box(x, y, width, height)):
                raise ValueError("The annotation target is outside the active window.")
        monitor = display.get_monitor_at_point(x + width // 2, y + height // 2)
        if monitor is None:
            raise ValueError("I couldn't identify the target display.")
        mx, my, mw, mh, _, _ = display_key(monitor)
        target = Box(x - mx, y - my, width, height)
        if not Box(0, 0, mw, mh).contains_box(target):
            raise ValueError("The target crosses a display edge.")
        return monitor, target

    def _focused(self):
        if not self.wayland:
            return self.display.get_default_screen().get_active_window()
        from point import active_compositor_window

        try:
            return active_compositor_window(timeout=0.15)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def _anchor_ok(self, anchor, focused):
        if self.wayland:
            from point import anchor_matches

            return isinstance(focused, dict) and anchor_matches(anchor, focused)
        return focused is not None and anchor.get("_gdk_window") == focused

    def _monitor(self, number=None):
        monitors = self._monitors()
        if not monitors:
            raise ValueError("No display is available for screen annotations.")
        if number is not None:
            if type(number) is not int or not 1 <= number <= len(monitors):
                raise ValueError(f"Choose a display from 1 to {len(monitors)}.")
            return monitors[number - 1]
        focused = self._focused()
        if self.wayland and focused:
            position, size = focused.get("at"), focused.get("size")
            if isinstance(position, list) and isinstance(size, list) and len(position) == len(size) == 2:
                if all(type(n) is int for n in [*position, *size]):
                    monitor = self.display.get_monitor_at_point(position[0] + size[0] // 2, position[1] + size[1] // 2)
                    if monitor in monitors:
                        return monitor
        elif focused is not None and not self.wayland:
            monitor = self.display.get_monitor_at_window(focused)
            if monitor in monitors:
                return monitor
        return self.display.get_primary_monitor() or monitors[0]

    def _selection(self, display=None):
        choices = [
            (surface, mark)
            for surface in self.surfaces.values()
            if display is None or display == surface.monitor
            for mark in surface.marks.values()
        ]
        for surface, mark in choices:
            if mark.number == self.selected:
                return surface, mark
        if choices:
            return max(choices, key=lambda item: item[1].number)
        raise ValueError("There is no annotation to edit.")

    def _number(self):
        number = self.next_number
        self.next_number += 1
        return number

    def _sync(self):
        for key, surface in list(self.surfaces.items()):
            if not surface.marks and surface.edit_mode is None:
                surface.window.destroy()
                del self.surfaces[key]
            elif self.hidden:
                surface.window.hide()
            else:
                surface.show()
        if self.display is not None:
            self.display.flush()
        if (self.surfaces or self.clipboard) and not self.timer:
            self.timer = gtk_modules()[2].timeout_add(250, self._expire)

    def _expire(self):
        if not self.surfaces and not self.clipboard:
            self.timer = 0
            return False
        now = self.clock()
        keys = {display_key(monitor) for monitor in self._monitors()} if self.surfaces else set()
        changed = False
        should_check_anchor = now >= self.next_anchor_check and any(
            mark.anchor for surface in self.surfaces.values() for mark in surface.marks.values()
        )
        focused = self._focused() if should_check_anchor else None
        if should_check_anchor:
            self.next_anchor_check = now + 0.75
        for key, surface in list(self.surfaces.items()):
            if key not in keys:
                surface.window.destroy()
                del self.surfaces[key]
                changed = True
                continue
            if surface.edit_mode is not None and surface.edit_deadline <= now:
                surface.finish()
                changed = True
            for number, mark in list(surface.marks.items()):
                if mark.expires <= now or (
                    should_check_anchor and mark.anchor and not self._anchor_ok(mark.anchor, focused)
                ):
                    surface.marks.pop(number)
                    if surface.drag is not None and surface.drag[0].number == number:
                        surface.drag = None
                    changed = True
        if self.clipboard and self.clipboard.expires <= now:
            self.clipboard = None
        if changed:
            self._sync()
        keep_running = bool(self.surfaces or self.clipboard)
        if not keep_running:
            self.timer = 0
        return keep_running

    def hide(self):
        """Withdraw ink and end any editor gesture before another task observes the screen."""
        self.hidden += 1
        if self.hidden == 1:
            for surface in self.surfaces.values():
                surface.finish()
            self._sync()

    def restore(self):
        if self.hidden:
            self.hidden -= 1
            if not self.hidden and (self.surfaces or self.clipboard):
                if self.timer:
                    gtk_modules()[2].source_remove(self.timer)
                    self.timer = 0
                self._expire()
                self._sync()

    def clear(self):
        """Remove every overlay, including its transient clipboard."""
        for surface in self.surfaces.values():
            surface.window.destroy()
        self.surfaces.clear()
        self.clipboard = self.selected = None
        self.next_anchor_check = 0
        if self.timer:
            gtk_modules()[2].source_remove(self.timer)
            self.timer = 0
        if self.display is not None:
            self.display.flush()

    def _add(self, surface, mark):
        if len(surface.marks) >= MAX_MARKS_PER_DISPLAY:
            oldest = next(iter(surface.marks))
            surface.marks.pop(oldest)
        surface.marks[mark.number] = mark
        self.selected = mark.number

    def _add_annotation(self, instruction, op, display_number, now):
        anchor = instruction.get("anchor")
        region = instruction.get("region")
        target = None
        kind = instruction.get("shape") if op == "shape" else op
        if op == "shape" and (not isinstance(kind, str) or kind not in SHAPES):
            raise ValueError("Unknown annotation shape.")
        if anchor is not None:
            if region is not None:
                raise ValueError("Choose a control or a screen position for the annotation.")
            monitor, target = self._bind_anchor(anchor)
            if display_number is not None and monitor != self._monitor(display_number):
                raise ValueError("That control is on a different display.")
            if not self.wayland:
                focused = self._focused()
                if focused is None:
                    raise ValueError("The control's window is no longer active.")
                anchor = {**anchor, "_gdk_window": focused}
        elif op == "outline":
            raise ValueError("An outline needs a verified on-screen control.")
        elif op == "shape" and (not isinstance(region, str) or region not in REGIONS):
            raise ValueError("Choose a visible control or a named screen position.")
        else:
            monitor = self._monitor(display_number)
        color = instruction.get("color", "white" if op == "callout" else "blue")
        if not isinstance(color, str) or color not in COLORS:
            raise ValueError("Unknown annotation color.")
        angle = instruction.get("angle")
        if angle is not None:
            angle = numeric(angle, -360, 360)
        content = clean_text(instruction.get("text")) if op == "callout" else ""
        surface = self._surface(monitor)
        try:
            if op == "shape" and target is None:
                x, y = REGIONS[region]
                width, height = min(110, surface.width * 0.14), min(72, surface.height * 0.13)
                target = Box(surface.width * x - width / 2, surface.height * y - height / 2, width, height)
            box = (
                surface.callout_box(content, target)
                if op == "callout"
                else target.pad(5).clamp(surface.width, surface.height)
            )
        except ValueError:
            self._sync()
            raise
        expires = now + (CALLOUT_SECONDS if op == "callout" else 8)
        mark = Mark(self._number(), kind, box, color, expires, content, anchor=anchor, target=target, angle=angle)
        self._add(surface, mark)
        self._sync()
        if op == "callout":
            return "Added a temporary screen label."
        return "Drew a temporary annotation." if op == "shape" else "Highlighted the matching control."

    def apply(self, instruction):
        """Apply one validated, local annotation operation and return an acknowledgement."""
        if not isinstance(instruction, dict) or not isinstance(instruction.get("op"), str):
            raise ValueError("Invalid annotation request.")
        op = instruction["op"]
        display_number = instruction.get("display")
        now = self.clock()
        if op in ("callout", "outline", "shape"):
            return self._add_annotation(instruction, op, display_number, now)
        if op == "clear" and display_number is None:
            self.clear()
            return "Cleared the screen annotations."
        if op in ("edit", "paste"):
            if op == "paste" and (self.clipboard is None or self.clipboard.expires <= now):
                raise ValueError("Copy or cut an annotation before pasting.")
            mode = instruction.get("mode", "select")
            if mode not in MODES:
                raise ValueError("Unknown annotation tool.")
            surface = self._surface(self._monitor(display_number))
            if op == "edit":
                for other in self.surfaces.values():
                    if other is not surface:
                        other.finish()
                surface.begin(mode)
                result = "Annotation tools are open. Click Done when you're finished."
            else:
                source = self.clipboard
                box = replace(source.box, x=source.box.x + 20, y=source.box.y + 20).clamp(surface.width, surface.height)
                self._add(surface, replace(source.transform(box), number=self._number(), expires=now + INK_SECONDS))
                result = "Pasted the annotation."
            self._sync()
            return result
        monitor = self._monitor(display_number) if display_number is not None else None
        if op == "undo":
            marks = [
                (number, surface)
                for surface in self.surfaces.values()
                if monitor is None or surface.monitor == monitor
                for number in surface.marks
            ]
            if not marks:
                raise ValueError("No screen annotation to undo.")
            number, surface = max(marks, key=lambda item: item[0])
            surface.marks.pop(number)
            if self.selected == number:
                self.selected = None
            self._sync()
            return "Removed the last annotation."
        if op in ("done", "clear"):
            for surface in self.surfaces.values():
                if monitor is None or surface.monitor == monitor:
                    surface.finish()
                    if op == "clear":
                        surface.marks.clear()
            self._sync()
            return "Closed the annotation tools." if op == "done" else "Cleared the annotations on that display."
        if op == "select":
            number = instruction.get("id")
            if type(number) is not int or number < 1:
                raise ValueError("Say the annotation number to select it.")
            for surface in self.surfaces.values():
                if number in surface.marks and (monitor is None or surface.monitor == monitor):
                    self.selected = number
                    self._sync()
                    return f"Selected annotation {number}."
            raise ValueError("That annotation isn't visible.")
        if op == "color":
            color = instruction.get("color")
            if not isinstance(color, str) or color not in COLORS:
                raise ValueError("Unknown annotation color.")
            for surface in self.surfaces.values():
                if surface.edit_mode and (monitor is None or surface.monitor == monitor):
                    surface.color = color
                    if self.selected in surface.marks:
                        self._edit(op, instruction, surface, surface.marks[self.selected], now)
                    self._sync()
                    return f"Set annotation color to {color}."
        surface, mark = self._selection(monitor)
        result = self._edit(op, instruction, surface, mark, now)
        self._sync()
        return result

    def _edit(self, op, instruction, surface, mark, now):
        self.selected = mark.number
        if op in ("copy", "cut", "delete"):
            if op != "delete":
                self.clipboard = replace(mark, anchor=None, target=None, expires=now + INK_SECONDS)
            if op != "copy":
                surface.marks.pop(mark.number)
                self.selected = None
            return {"copy": "Copied the annotation.", "cut": "Cut the annotation.", "delete": "Erased the annotation."}[
                op
            ]
        if op == "color":
            color = instruction.get("color")
            if not isinstance(color, str) or color not in COLORS:
                raise ValueError("Unknown annotation color.")
            surface.color = color
            mark = replace(mark, color=color)
        elif op == "angle":
            if mark.kind not in ("callout", "outline"):
                raise ValueError("Select a callout or outline to change its pointer angle.")
            mark = replace(mark, angle=numeric(instruction.get("angle"), -360, 360))
        elif op in ("move", "resize"):
            box = mark.box
            if op == "move":
                dx = numeric(instruction.get("dx"), -999, 999)
                dy = numeric(instruction.get("dy"), -999, 999)
                changed = replace(box, x=box.x + dx, y=box.y + dy)
            else:
                scale = numeric(instruction.get("factor"), 0.5, 2.0)
                changed = replace(box, w=max(16, box.w * scale), h=max(16, box.h * scale))
            mark = mark.transform(changed.clamp(surface.width, surface.height))
            if mark.kind == "callout" and mark.target and mark.box.overlaps(mark.target.pad(4)):
                raise ValueError("That would cover the annotated control.")
        else:
            raise ValueError("Unknown annotation operation.")
        surface.marks[mark.number] = mark
        return {
            "move": "Moved the annotation.",
            "resize": "Resized the annotation.",
            "angle": "Updated the annotation pointer.",
            "color": "Changed the annotation color.",
        }[op]


class Surface:
    """A transparent surface on one monitor. Tools never send input to another app."""

    def __init__(self, layer, monitor, key):
        self.layer = layer
        self.monitor = monitor
        self.x, self.y, self.width, self.height = key[:4]
        self.marks = {}
        self.edit_mode = None
        self.edit_deadline = 0
        self.color = "blue"
        self.stroke = []
        self.drag = None
        self.pending_shape = None
        self.cairo, self.Gdk, self.GLib, Gtk, self.Pango, self.PangoCairo, shell = gtk_modules()
        window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        window.set_title("Freefall screen annotations")
        window.set_decorated(False)
        window.set_accept_focus(False)
        window.set_focus_on_map(False)
        window.set_skip_taskbar_hint(True)
        window.set_skip_pager_hint(True)
        window.set_app_paintable(True)
        window.set_resizable(False)
        visual = window.get_screen().get_rgba_visual()
        if visual is None:
            window.destroy()
            raise ValueError("This display doesn't have a transparent overlay format.")
        window.set_visual(visual)
        window.set_default_size(self.width, self.height)
        if layer.wayland:
            shell.init_for_window(window)
            shell.set_namespace(window, "freefall-annotation")
            shell.set_layer(window, shell.Layer.OVERLAY)
            shell.set_monitor(window, monitor)
            for edge in (shell.Edge.TOP, shell.Edge.BOTTOM, shell.Edge.LEFT, shell.Edge.RIGHT):
                shell.set_anchor(window, edge, True)
            shell.set_exclusive_zone(window, -1)
            shell.set_keyboard_mode(window, shell.KeyboardMode.NONE)
        else:
            window.set_type_hint(self.Gdk.WindowTypeHint.NOTIFICATION)
            window.set_keep_above(True)
            window.move(self.x, self.y)
        window.add_events(
            self.Gdk.EventMask.BUTTON_PRESS_MASK
            | self.Gdk.EventMask.BUTTON_RELEASE_MASK
            | self.Gdk.EventMask.BUTTON1_MOTION_MASK
        )
        self.window = window
        tray = Gtk.Fixed()
        window.add(tray)
        self.buttons = {}
        style = Gtk.CssProvider()
        style.load_from_data(TOOLBAR_CSS)
        for action, label, box in self._toolbar():
            button = Gtk.Button(label=label)
            button.set_can_focus(False)
            button.set_no_show_all(True)
            button.set_size_request(int(box.w), int(box.h))
            context = button.get_style_context()
            context.add_provider(style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            context.add_class("freefall-ink-tool")
            if action == "done":
                context.add_class("done")
            button.connect("clicked", lambda _button, name=action: self._tool(name))
            tray.put(button, int(box.x), int(box.y))
            self.buttons[action] = button
        window.connect("draw", self._draw)
        window.connect("realize", self._realize)
        window.connect("map-event", self._remap)
        window.connect("button-press-event", self._press)
        window.connect("motion-notify-event", self._motion)
        window.connect("button-release-event", self._release)
        window.connect("grab-broken-event", self._grab_broken)
        window.connect("delete-event", self._close_editor)

    def _realize(self, _window):
        self.pending_shape = None
        self._input_shape()

    def _remap(self, _window, _event):
        # Layer Shell can recreate the compositor surface after hiding.
        self.pending_shape = None
        self._input_shape()
        return False

    def show(self):
        if not self.window.get_visible():
            self.window.show_all()
            if not self.layer.wayland:
                self.window.move(self.x, self.y)
        self._input_shape()
        for action, button in self.buttons.items():
            button.set_visible(self.edit_mode is not None)
            button.get_style_context().remove_class("active")
            if action == self.edit_mode:
                button.get_style_context().add_class("active")
            if action == "color":
                button.set_label(self.color.title())
                button.set_tooltip_text(f"Annotation color is {self.color}. Click to change color.")
            if action in ("copy", "cut"):
                button.set_sensitive(self.layer.selected in self.marks)
            if action == "paste":
                button.set_sensitive(bool(self.layer.clipboard and self.layer.clipboard.expires > self.layer.clock()))
        self.window.queue_draw()

    def callout_box(self, content, target):
        max_width = min(280, max(48, self.width // 3))
        layout = text_layout(self.window, self.Pango, content, max_width)
        width, height = layout.get_pixel_size()
        occupied = [mark.box for mark in self.marks.values() if mark.kind == "callout"]
        return place_callout(
            self.width,
            self.height,
            (max(74, width + 24), max(36, height + 18)),
            target,
            occupied=occupied,
        )

    def begin(self, mode):
        self.finish()
        self.edit_mode = mode
        self.edit_deadline = self.layer.clock() + EDIT_SECONDS

    def finish(self):
        self.edit_mode = None
        self.stroke.clear()
        if self.drag is not None:
            original = self.drag[0]
            if original.number in self.marks:
                self.marks[original.number] = original
            self.drag = None
        self._input_shape()

    def _extend_edit(self):
        self.edit_deadline = self.layer.clock() + EDIT_SECONDS

    def _toolbar(self):
        actions = [
            ("select", "Select"),
            ("pen", "Pen"),
            ("marker", "Marker"),
            ("erase", "Erase"),
            ("color", "Color"),
            ("copy", "Copy"),
            ("cut", "Cut"),
            ("paste", "Paste"),
            ("done", "Done"),
        ]
        column_width, row_height = 56, 33
        columns = min(len(actions), max(1, (self.width - 24) // column_width))
        rows = math.ceil(len(actions) / columns)
        left = (self.width - columns * column_width) // 2
        top = self.height - 18 - row_height * rows
        return [
            (
                name,
                label,
                Box(left + i % columns * column_width, top + i // columns * row_height, column_width, row_height),
            )
            for i, (name, label) in enumerate(actions)
        ]

    def _input_shape(self):
        gdk_window = self.window.get_window()
        if gdk_window is None:
            return
        boxes = []
        if self.edit_mode in ("pen", "marker"):
            boxes = [Box(0, 0, self.width, self.height)]
        elif self.edit_mode is not None:
            boxes = [box for _, _, box in self._toolbar()]
            boxes += [box for mark in self.marks.values() for box in self._mark_hit_boxes(mark)]
        shapes = []
        monitor_box = Box(0, 0, self.width, self.height)
        for box in boxes:
            left, top = max(0, math.floor(box.x)), max(0, math.floor(box.y))
            right, bottom = min(self.width, math.ceil(box.right)), min(self.height, math.ceil(box.bottom))
            if monitor_box.contains(left, top) and left < right and top < bottom:
                shapes.append((left, top, right - left, bottom - top))
        if shapes != self.pending_shape:
            region = self.cairo.Region() if shapes else passive_input_region(self.cairo, self.layer.wayland)
            for rect in shapes:
                region.union(self.cairo.RectangleInt(*rect))
            gdk_window.input_shape_combine_region(region, 0, 0)
            self.pending_shape = shapes

    def _close_editor(self, _window, _event):
        self.finish()
        self.layer._sync()
        return True

    def _grab_broken(self, _window, _event):
        self.stroke.clear()
        if self.drag is not None:
            original = self.drag[0]
            self.marks[original.number] = original
            self.drag = None
        self._input_shape()
        self.window.queue_draw()
        return False

    def _press(self, _window, event):
        if self.edit_mode is None or event.button != 1:
            return False
        self._extend_edit()
        x, y = event.x, event.y
        for action, _, box in self._toolbar():
            if box.contains(x, y):
                self._tool(action)
                return True
        if self.edit_mode in ("pen", "marker"):
            self.stroke = [(x, y)]
        else:
            for mark in reversed(self.marks.values()):
                if not any(box.contains(x, y) for box in self._mark_hit_boxes(mark)):
                    continue
                if self.edit_mode == "erase":
                    self.marks.pop(mark.number)
                    self._input_shape()
                else:
                    self.layer.selected = mark.number
                    resizing = Box(mark.box.right - 8, mark.box.bottom - 8, 16, 16).contains(x, y)
                    self.drag = (mark, x, y, resizing)
                break
        self.show()
        return True

    def _tool(self, action):
        if self.edit_mode is None:
            return
        self._extend_edit()
        if action in MODES:
            self.begin(action)
        elif action == "color":
            colors = tuple(COLORS)
            self.color = colors[(colors.index(self.color) + 1) % len(colors)]
            mark = self.marks.get(self.layer.selected)
            if mark is not None:
                self.marks[mark.number] = replace(mark, color=self.color)
        elif action == "done":
            self.finish()
        elif action in ("copy", "cut", "paste"):
            if action == "paste":
                clipboard = self.layer.clipboard
                if clipboard and clipboard.expires > self.layer.clock():
                    box = replace(clipboard.box, x=clipboard.box.x + 20, y=clipboard.box.y + 20)
                    mark = clipboard.transform(box.clamp(self.width, self.height))
                    self.layer._add(
                        self, replace(mark, number=self.layer._number(), expires=self.layer.clock() + INK_SECONDS)
                    )
            else:
                mark = self.marks.get(self.layer.selected)
                if mark is not None:
                    self.layer._edit(action, {}, self, mark, self.layer.clock())
        self.layer._sync()

    def _motion(self, _window, event):
        if self.stroke:
            x, y = self.stroke[-1]
            if len(self.stroke) < MAX_POINTS and (x - event.x) ** 2 + (y - event.y) ** 2 >= 4:
                self.stroke.append((event.x, event.y))
        elif self.drag is not None and self.edit_mode == "select":
            mark, start_x, start_y, resizing = self.drag
            dx, dy = event.x - start_x, event.y - start_y
            box = mark.box
            if resizing:
                box = replace(box, w=max(18, box.w + dx), h=max(18, box.h + dy))
            else:
                box = replace(box, x=box.x + dx, y=box.y + dy)
            box = box.clamp(self.width, self.height)
            if mark.kind != "callout" or mark.target is None or not box.overlaps(mark.target.pad(4)):
                self.marks[mark.number] = mark.transform(box)
        else:
            return False
        self._extend_edit()
        self.window.queue_draw()
        return True

    def _release(self, window, event):
        if event.button != 1:
            return False
        if self.stroke:
            self._motion(window, event)
            mark = make_stroke(
                self.layer._number(),
                self.stroke,
                self.color,
                self.edit_mode,
                self.layer.clock() + INK_SECONDS,
                self.width,
                self.height,
            )
            self.layer._add(self, mark)
            self.stroke.clear()
        self.drag = None
        self.show()
        return self.edit_mode is not None

    def _rgb(self, cr, color, opacity=1):
        cr.set_source_rgba(*COLORS[color], opacity)

    def _pointer_path(self, mark):
        if mark.target is None and mark.angle is None and mark.kind != "arrow":
            return
        box = mark.box
        x, y = box.center
        outside = mark.kind in ("outline", "arrow")
        if outside:
            target_x, target_y = x, y
            x, y = x, box.y - 30 if box.y >= 45 else box.bottom + 30
        elif mark.target is not None:
            target_x, target_y = mark.target.center
        else:
            target_x, target_y = x, y - 1
        if mark.angle is None:
            angle = math.atan2(target_y - y, target_x - x)
            perimeter = box if outside else mark.target
            target_x, target_y = perimeter.center
            ux, uy = math.cos(angle), math.sin(angle)
            distance = min(perimeter.w / max(2 * abs(ux), 1e-6), perimeter.h / max(2 * abs(uy), 1e-6))
            tip_x, tip_y = target_x - ux * (distance + 5), target_y - uy * (distance + 5)
            length = 22 if outside else min(28, math.hypot(tip_x - x, tip_y - y))
        else:
            angle = math.radians(mark.angle)
            ux, uy = math.cos(angle), math.sin(angle)
            distance = min(box.w / max(2 * abs(ux), 1e-6), box.h / max(2 * abs(uy), 1e-6))
            if outside:
                tip_x, tip_y, length = box.center[0] - ux * (distance + 5), box.center[1] - uy * (distance + 5), 22
            else:
                tip_x, tip_y, length = x + ux * (distance + 24), y + uy * (distance + 24), 24
        if not Box(5, 5, self.width - 10, self.height - 10).contains(tip_x, tip_y):
            return
        return (
            (tip_x - ux * length, tip_y - uy * length),
            (tip_x, tip_y),
            (tip_x - ux * 9 - uy * 5, tip_y - uy * 9 + ux * 5),
            (tip_x - ux * 9 + uy * 5, tip_y - uy * 9 - ux * 5),
        )

    def _mark_hit_boxes(self, mark):
        boxes = [mark.box.pad(10)]
        if mark.kind == "callout" and mark.angle is None:
            return boxes
        if mark.kind in ("arrow", "outline", "callout") and (path := self._pointer_path(mark)):
            x, y = zip(*path)
            boxes.append(Box(min(x), min(y), max(x) - min(x), max(y) - min(y)).pad(6))
        return boxes

    def _pointer(self, cr, mark):
        path = self._pointer_path(mark)
        if path is None:
            return
        start, tip, head_left, head_right = path
        cr.move_to(*start)
        cr.line_to(*tip)
        cr.move_to(*head_left)
        cr.line_to(*tip)
        cr.line_to(*head_right)
        cr.set_source_rgba(0.03, 0.06, 0.08, 0.95)
        cr.set_line_width(6)
        cr.stroke_preserve()
        self._rgb(cr, mark.color)
        cr.set_line_width(2.5)
        cr.stroke()

    def _bubble_tail(self, cr, mark):
        box = mark.box
        x, y = box.center
        if mark.target:
            target_x, target_y = mark.target.center
            dx, dy = target_x - x, target_y - y
        else:
            dx, dy = 0, 1
        if abs(dx) * box.h > abs(dy) * box.w:
            edge = box.right - 1 if dx > 0 else box.x + 1
            tip = edge + math.copysign(9, dx)
            cr.move_to(edge, y - 6)
            cr.line_to(tip, y)
            cr.line_to(edge, y + 6)
        else:
            edge = box.bottom - 1 if dy > 0 else box.y + 1
            tip = edge + math.copysign(9, dy)
            cr.move_to(x - 6, edge)
            cr.line_to(x, tip)
            cr.line_to(x + 6, edge)
        cr.close_path()
        cr.set_source_rgba(0.055, 0.055, 0.06, 0.97)
        cr.fill()

    def _draw_shape(self, cr, mark):
        box = mark.box
        if mark.kind == "arrow":
            self._pointer(cr, mark)
            return
        if mark.kind == "circle":
            cr.save()
            cr.translate(*box.center)
            cr.scale(box.w / 2, box.h / 2)
            cr.new_sub_path()
            cr.arc(0, 0, 1, 0, math.tau)
            cr.close_path()
            cr.restore()
        elif mark.kind == "underline":
            cr.move_to(box.x, box.bottom)
            cr.line_to(box.right, box.bottom)
        else:
            rounded(cr, box, 8)
        if mark.kind == "highlight":
            self._rgb(cr, mark.color, 0.21)
            cr.fill_preserve()
        cr.set_source_rgba(0.035, 0.035, 0.04, 0.92)
        cr.set_line_width(6)
        cr.stroke_preserve()
        self._rgb(cr, mark.color)
        cr.set_line_width(2.5)
        cr.stroke()

    def _draw_mark(self, cr, mark):
        # Pango's text origin remains the Cairo current point. Each mark
        # paints independently, including an arc drawn after a speech bubble.
        cr.new_path()
        box = mark.box
        if mark.kind == "callout":
            if mark.angle is not None:
                self._pointer(cr, mark)
            else:
                self._bubble_tail(cr, mark)
            rounded(cr, box, 13)
            cr.set_source_rgba(0.055, 0.055, 0.06, 0.97)
            cr.fill_preserve()
            cr.set_source_rgba(0.56, 0.56, 0.6, 0.5)
            cr.set_line_width(1)
            cr.stroke()
            cr.save()
            cr.rectangle(box.x + 8, box.y + 5, max(1, box.w - 16), max(1, box.h - 10))
            cr.clip()
            layout = text_layout(self.window, self.Pango, mark.text, box.w - 24)
            self._rgb(cr, mark.color)
            cr.move_to(box.x + 12, box.y + 9)
            self.PangoCairo.show_layout(cr, layout)
            cr.restore()
        elif mark.kind == "outline":
            rounded(cr, box, 9)
            cr.set_source_rgba(0.03, 0.06, 0.09, 0.95)
            cr.set_line_width(6)
            cr.stroke_preserve()
            self._rgb(cr, mark.color)
            cr.set_line_width(2.5)
            cr.stroke()
            self._pointer(cr, mark)
        elif mark.kind in SHAPES:
            self._draw_shape(cr, mark)
        else:
            x, y = mark.points[0]
            cr.move_to(x, y)
            cr.line_to(x + 0.01, y)
            for x, y in mark.points[1:]:
                cr.line_to(x, y)
            if mark.kind == "pen":
                cr.set_source_rgba(0.03, 0.06, 0.09, 0.7)
                cr.set_line_width(mark.width + 2)
                cr.stroke_preserve()
            self._rgb(cr, mark.color, 0.39 if mark.kind == "marker" else 1.0)
            cr.set_line_width(mark.width)
            cr.stroke()

    def _draw_editor(self, cr):
        if self.edit_mode in ("pen", "marker"):
            cr.rectangle(1, 1, self.width - 2, self.height - 2)
            self._rgb(cr, "blue", 0.7)
            cr.set_line_width(2)
            cr.stroke()
        selected = self.marks.get(self.layer.selected)
        if selected is not None and self.edit_mode == "select":
            box = selected.box
            cr.rectangle(box.x - 3, box.y - 3, box.w + 6, box.h + 6)
            cr.set_source_rgba(0.0, 0.08, 0.14, 0.8)
            cr.set_line_width(4)
            cr.stroke_preserve()
            self._rgb(cr, "blue")
            cr.set_line_width(1)
            cr.set_dash((3, 3))
            cr.stroke()
            cr.set_dash(())
            rounded(cr, Box(box.right - 4, box.bottom - 4, 9, 9), 2)
            self._rgb(cr, "blue")
            cr.fill()
        buttons = self._toolbar()
        first, last = buttons[0][2], buttons[-1][2]
        right = max(box.right for _, _, box in buttons)
        rounded(cr, Box(first.x - 4, first.y - 4, right - first.x + 8, last.bottom - first.y + 8), 13)
        cr.set_source_rgba(0.04, 0.055, 0.073, 0.97)
        cr.fill()
        if selected is not None:
            info = text_layout(self.window, self.Pango, f"Annotation {selected.number}", 104, pixels=11, lines=1)
            width, height = info.get_pixel_size()
            badge = Box(first.x, first.y - height - 15, width + 16, height + 8)
            rounded(cr, badge, 8)
            cr.set_source_rgba(0.04, 0.055, 0.073, 0.97)
            cr.fill()
            self._rgb(cr, "white")
            cr.move_to(badge.x + 8, badge.y + 4)
            self.PangoCairo.show_layout(cr, info)

    def _draw(self, _window, cr):
        cr.save()
        cr.set_operator(self.cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.restore()
        cr.set_line_cap(self.cairo.LINE_CAP_ROUND)
        cr.set_line_join(self.cairo.LINE_JOIN_ROUND)
        for mark in self.marks.values():
            self._draw_mark(cr, mark)
        if self.stroke and self.edit_mode in ("pen", "marker"):
            preview = make_stroke(0, self.stroke, self.color, self.edit_mode, 0, self.width, self.height)
            self._draw_mark(cr, preview)
        if self.edit_mode is not None:
            self._draw_editor(cr)
        return False
