"""An attended review of one pointer gesture on its selected Wayland output."""

from __future__ import annotations

from collections.abc import Callable
import math
import time
import unicodedata


CARD_WIDTH = 332
CARD_HEIGHT = 156
CARD_MARGIN = 24
PREFLIGHT_INTERVAL_MS = 220
COUNTDOWN_SECONDS = 5
MAX_TICK_GAP = 1.2
GESTURE_NAMES = {
    "click": "Click the marked point",
    "drag": "Drag between the marked points",
    "hold": "Hold the marked point for 0.6 seconds",
    "move": "Move to the marked point",
    "scroll": "Scroll at the marked point",
}
CSS = b"""
window.freefall-review-marker { background: transparent; }
window.freefall-review-popover { background: transparent; }
.freefall-review-card {
    background-color: #151515;
    border: 1px solid #3a3a3a;
    border-radius: 15px;
    color: #f4f4f4;
    font-family: Geist, Sans;
    padding: 13px;
}
.freefall-review-title { color: #f4f4f4; font-weight: 700; font-size: 14px; }
.freefall-review-detail { color: #c8c8c8; font-size: 12px; }
.freefall-review-countdown { color: #f4f4f4; font-weight: 700; font-size: 14px; }
.freefall-review-card button {
    background: #2b2b2b;
    border: 1px solid #484848;
    border-radius: 8px;
    color: #f4f4f4;
    box-shadow: none;
    padding: 5px 11px;
}
.freefall-review-card button:hover { background: #393939; }
.freefall-review-card button.approve {
    background: #f4f4f4;
    color: #171717;
    border-color: #f4f4f4;
    font-weight: 700;
}
.freefall-review-card button.approve:hover { background: #dadada; }
"""


def _clean(value, limit):
    if not isinstance(value, str):
        return ""
    text = "".join(c if not unicodedata.category(c).startswith("C") else " " for c in value)
    return " ".join(text.split())[:limit]


def _intersects_box(start, end, left, top, right, bottom):
    """Clip the segment against a closed rectangle."""
    enter, leave = 0.0, 1.0
    for origin, destination, lower, upper in (
        (start[0], end[0], left, right),
        (start[1], end[1], top, bottom),
    ):
        delta = destination - origin
        if delta == 0:
            if not lower <= origin <= upper:
                return False
            continue
        first, last = sorted(((lower - origin) / delta, (upper - origin) / delta))
        enter, leave = max(enter, first), min(leave, last)
        if enter > leave:
            return False
    return True


def _card_offset(monitor_rect, target_rect, points, cursor):
    """Find an output-local card position inside the visible portion of the target app."""
    mx, my, mw, mh = monitor_rect
    tx, ty, tw, th = target_rect
    left = max(mx, tx) + CARD_MARGIN
    top = max(my, ty) + CARD_MARGIN
    right = min(mx + mw, tx + tw) - CARD_MARGIN - CARD_WIDTH
    bottom = min(my + mh, ty + th) - CARD_MARGIN - CARD_HEIGHT
    if left > right or top > bottom:
        return None
    for y in dict.fromkeys((bottom, (top + bottom) // 2, top)):
        for x in dict.fromkeys((right, left, (left + right) // 2)):
            box = (
                x - CARD_MARGIN,
                y - CARD_MARGIN,
                x + CARD_WIDTH + CARD_MARGIN,
                y + CARD_HEIGHT + CARD_MARGIN,
            )
            if _intersects_box(cursor, cursor, *box):
                continue
            # A drag follows a straight path, including its two endpoints.
            if points and _intersects_box(points[0], points[-1], *box):
                continue
            return x - mx, y - my
    return None


def _heading(gesture):
    if gesture.kind == "key":
        from gestures import BROWSER_CLOSE_TAB, BROWSER_CLOSE_WINDOW

        if gesture.shortcut == BROWSER_CLOSE_WINDOW:
            return "Close browser window"
        if gesture.shortcut == BROWSER_CLOSE_TAB:
            return "Close active browser tab"
        keys = " + ".join(key.upper() for key in gesture.shortcut.split("+"))
        return f"Press {keys}"
    if gesture.kind != "scroll":
        return GESTURE_NAMES[gesture.kind]
    direction = "down" if gesture.detents > 0 else "up"
    steps = abs(gesture.detents)
    units = "step" if steps == 1 else "steps"
    return f"Scroll {direction} {steps} {units}"


def _draw_marker(_widget, cr, points):
    if len(points) == 2:
        cr.move_to(*points[0])
        cr.line_to(*points[1])
        cr.set_line_width(3.5)
        cr.set_source_rgba(0.05, 0.11, 0.19, 0.95)
        cr.stroke_preserve()
        cr.set_dash([5, 4])
        cr.set_line_width(1.5)
        cr.set_source_rgba(0.45, 0.78, 1, 1)
        cr.stroke()
        cr.set_dash([])
    for x, y in points:
        cr.arc(x, y, 13, 0, math.tau)
        cr.set_line_width(5)
        cr.set_source_rgba(0.05, 0.11, 0.19, 0.95)
        cr.stroke_preserve()
        cr.set_line_width(2)
        cr.set_source_rgba(0.45, 0.78, 1, 1)
        cr.stroke()
        cr.arc(x, y, 2, 0, math.tau)
        cr.fill()
    return False


def _countdown_clock():
    return time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)


def _countdown_elapsed(started, previous, now):
    monotonic_gap = now[0] - previous[0]
    boot_gap = now[1] - previous[1]
    if not (0 <= monotonic_gap <= MAX_TICK_GAP and 0 <= boot_gap <= MAX_TICK_GAP):
        return None
    if abs((now[1] - started[1]) - (now[0] - started[0])) > 0.25:
        return None
    return now[0] - started[0]


def review(
    target,
    gesture,
    *,
    description: str,
    cancelled: Callable[[], bool],
    timeout: float = 15.0,
    countdown_allowed: Callable[[], bool] | None = None,
) -> bool:
    """Return approval from the currently visible review. Failure and expiry cancel."""
    return _review(
        target,
        gesture,
        description=description,
        cancelled=cancelled,
        timeout=timeout,
        countdown_allowed=countdown_allowed,
    )


def review_launch(target, display_name, *, cancelled, countdown_allowed=None, draft=False):
    """Review opening an installed app, with an optional unsent draft."""
    if type(draft) is not bool or not display_name or _clean(display_name, 64) != display_name:
        return False
    return _review(
        target,
        None,
        description="Type in empty draft · No submit" if draft else "Open or focus the installed app",
        cancelled=cancelled,
        timeout=15.0,
        countdown_allowed=countdown_allowed,
        launch_name=display_name,
        **({"launch_draft": True} if draft else {}),
    )


def _review(target, gesture, *, description, cancelled, timeout, countdown_allowed, launch_name="", launch_draft=False):
    import gestures

    try:
        if not isinstance(target, gestures.Target):
            return False
        if not launch_name:
            gestures._check_shape(target, gesture)
        if not math.isfinite(timeout) or timeout <= 0:
            return False
        expires = time.monotonic() + min(timeout, 30)
        review_clock = _countdown_clock() if countdown_allowed is not None else None
        description = _clean(description, 160)
        app_name = launch_name or _clean(target.app, 66)
        if not description or not app_name:
            return False
        x, y, _, _ = target.monitor_rect
        global_points = []
        if gesture is not None and gesture.kind != "key":
            global_points.append(gesture.at)
            if gesture.end is not None:
                global_points.append(gesture.end)
        offset = _card_offset(target.monitor_rect, target.rect, global_points, target.cursor)
        if offset is None or cancelled() is not False:
            return False
        points = [(px - x, py - y) for px, py in global_points]

        import cairo
        import gi

        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GtkLayerShell", "0.1")
        from gi.repository import Gdk, GLib, Gtk, GtkLayerShell, Pango

        if not Gtk.init_check()[0]:
            return False
        display = Gdk.Display.get_default()
        if display is None or "wayland" not in display.__gtype__.name.casefold():
            return False
        if not GtkLayerShell.is_supported():
            return False

        def matching_monitor():
            matches = []
            for i in range(display.get_n_monitors()):
                candidate = display.get_monitor(i)
                if candidate is not None:
                    rect = candidate.get_geometry()
                    if (rect.x, rect.y, rect.width, rect.height) == target.monitor_rect:
                        matches.append(candidate)
            return matches[0] if len(matches) == 1 else None

        monitor = matching_monitor()
        if monitor is None:
            return False
    except (ImportError, OSError, TypeError, ValueError, InterruptedError):
        return False

    windows = []
    callbacks = []
    loop = GLib.MainLoop()
    provider = Gtk.CssProvider()
    provider.load_from_data(CSS)
    approved = False
    finished = False

    def still_current():
        try:
            if review_clock is not None:
                now = _countdown_clock()
                if abs((now[1] - review_clock[1]) - (now[0] - review_clock[0])) > 0.25:
                    return False
            return (
                time.monotonic() < expires
                and cancelled() is False
                and (countdown_allowed is None or countdown_allowed() is True)
                and matching_monitor() == monitor
                and target.same_view(gestures.capture_target(locked=cancelled))
            )
        except Exception:
            return False

    def finish(accept=False):
        nonlocal approved, finished
        if not finished:
            approved = accept
            finished = True
            loop.quit()

    def layer(name, full=False):
        window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        windows.append(window)
        window.set_title("Freefall pointer review")
        window.set_decorated(False)
        window.set_resizable(False)
        window.set_accept_focus(False)
        window.set_focus_on_map(False)
        window.set_app_paintable(True)
        visual = window.get_screen().get_rgba_visual()
        if visual is None:
            raise ValueError("Display lacks a transparent visual.")
        window.set_visual(visual)
        window.get_style_context().add_class(name)
        GtkLayerShell.init_for_window(window)
        GtkLayerShell.set_namespace(window, name)
        GtkLayerShell.set_layer(window, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_monitor(window, monitor)
        GtkLayerShell.set_keyboard_mode(window, GtkLayerShell.KeyboardMode.NONE)
        GtkLayerShell.set_exclusive_zone(window, -1)
        for edge in (GtkLayerShell.Edge.TOP, GtkLayerShell.Edge.LEFT):
            GtkLayerShell.set_anchor(window, edge, True)
        if full:
            for edge in (GtkLayerShell.Edge.BOTTOM, GtkLayerShell.Edge.RIGHT):
                GtkLayerShell.set_anchor(window, edge, True)

            # GDK Wayland sends an empty Cairo region as a null input region.
            # A nonempty region outside the surface keeps every visible pixel passive.
            def pass_through(widget, *_):
                region = cairo.Region(cairo.RectangleInt(-2, -2, 1, 1))
                widget.get_window().input_shape_combine_region(region, 0, 0)
                return False

            window.connect("realize", pass_through)
            window.connect("map-event", pass_through)
        else:
            GtkLayerShell.set_margin(window, GtkLayerShell.Edge.LEFT, offset[0])
            GtkLayerShell.set_margin(window, GtkLayerShell.Edge.TOP, offset[1])
            window.set_default_size(CARD_WIDTH, CARD_HEIGHT)
        window.connect("delete-event", lambda *_: (finish(), True)[1])
        window.connect("destroy", lambda *_: finish())
        return window

    try:
        if not still_current():
            return False
        screen = Gdk.Screen.get_default()
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        marker = None
        painted = set()
        started = previous = None
        if points:
            marker = layer("freefall-review-marker", full=True)
            marker.connect("draw", _draw_marker, points)
        popover = layer("freefall-review-popover")

        def validate_size(_widget, allocation):
            if allocation.width > CARD_WIDTH or allocation.height > CARD_HEIGHT:
                finish()

        popover.connect("size-allocate", validate_size)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=7)
        card.get_style_context().add_class("freefall-review-card")
        popover.add(card)
        if launch_name:
            title = "Open app and type" if launch_draft else "Open application"
        else:
            title = _heading(gesture)
        heading = Gtk.Label(label=title, xalign=0)
        heading.get_style_context().add_class("freefall-review-title")
        card.pack_start(heading, False, False, 0)
        app = Gtk.Label(label=app_name, xalign=0)
        if launch_name:
            app.set_line_wrap(True)
            app.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            app.set_tooltip_text(app_name)
        else:
            app.set_ellipsize(Pango.EllipsizeMode.END)
        app.set_max_width_chars(28)
        app.get_style_context().add_class("freefall-review-detail")
        card.pack_start(app, False, False, 0)
        context = Gtk.Label(label=description, xalign=0)
        context.set_ellipsize(Pango.EllipsizeMode.END)
        context.set_max_width_chars(34)
        context.set_tooltip_text(description)
        context.get_style_context().add_class("freefall-review-detail")
        card.pack_start(context, True, True, 0)
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.pack_start(footer, False, False, 0)
        accept = Gtk.Button(label="Run now" if countdown_allowed is not None else "Approve")
        accept.get_style_context().add_class("approve")
        accept.set_can_focus(False)
        cancel = Gtk.Button(label="Cancel")
        cancel.set_can_focus(False)
        footer.pack_end(accept, False, False, 0)
        footer.pack_end(cancel, False, False, 0)

        def shown():
            return popover.get_mapped() and (marker is None or marker.get_mapped())

        if countdown_allowed is not None:
            remaining = Gtk.Label(label=f"{COUNTDOWN_SECONDS}s", xalign=0)
            remaining.get_style_context().add_class("freefall-review-countdown")
            footer.pack_start(remaining, False, False, 0)

            def mark_painted(widget, _context):
                if widget.get_mapped():
                    painted.add(widget)
                return False

            for surface in windows:
                surface.connect_after("draw", mark_painted)
                surface.connect("unmap", lambda *_: finish())

        def watchdog():
            nonlocal started, previous
            if not still_current():
                finish()
            elif countdown_allowed is not None and shown() and len(painted) == len(windows):
                now = _countdown_clock()
                if started is None:
                    started = previous = now
                else:
                    elapsed = _countdown_elapsed(started, previous, now)
                    previous = now
                    if elapsed is None:
                        finish()
                    elif elapsed >= COUNTDOWN_SECONDS:
                        finish(True)
                    else:
                        remaining.set_text(f"{math.ceil(COUNTDOWN_SECONDS - elapsed)}s")
            elif started is not None:
                finish()
            # Keep the source owned by this invocation until teardown.
            return GLib.SOURCE_CONTINUE

        def activate(_button):
            event = Gtk.get_current_event()
            if (
                event is not None
                and event.get_event_type() == Gdk.EventType.BUTTON_RELEASE
                and event.get_button() == (True, 1)
                and not event.any.send_event
                and shown()
            ):
                finish(still_current())

        accept.connect("clicked", activate)
        cancel.connect("clicked", lambda *_: finish())
        popover.connect(
            "key-press-event",
            lambda _, event: (finish(), True)[1] if event.keyval == Gdk.KEY_Escape else False,
        )
        if marker is not None:
            marker.show_all()
        popover.show_all()
        display.flush()
        if not finished:
            callbacks.append(GLib.timeout_add(PREFLIGHT_INTERVAL_MS, watchdog))
            loop.run()
    except (AttributeError, OSError, TypeError, ValueError):
        approved = False
    finally:
        for source in callbacks:
            GLib.source_remove(source)
        for window in reversed(windows):
            window.destroy()
        if windows:
            Gtk.StyleContext.remove_provider_for_screen(screen, provider)
        display.sync()
    return approved and still_current()
