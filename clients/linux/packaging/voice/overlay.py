"""Small, non-focusable Freefall voice surface for the system GTK process."""

import math
import time

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk, Pango  # noqa: E402

try:
    gi.require_version("GdkX11", "3.0")
    from gi.repository import GdkX11
except (ImportError, ValueError):
    GdkX11 = None

try:
    gi.require_version("GtkLayerShell", "0.1")
    from gi.repository import GtkLayerShell
except (ImportError, ValueError):
    GtkLayerShell = None


CSS = b"""
window.freefall-voice { background-color: transparent; }
.freefall-pill, .freefall-drawer, .freefall-bubble {
    background-color: #0E0E0E;
    border: 1px solid #343434;
    color: #F2F2F2;
    font-family: Geist, "Space Grotesk", Sans;
    font-size: 14px;
}
.freefall-pill {
    border-radius: 21px;
    padding: 3px 5px;
}
.freefall-drawer {
    border-radius: 16px;
    padding: 7px 9px;
}
.freefall-bubble {
    background-color: #151515;
    border-radius: 15px;
    padding: 8px 12px;
}
.freefall-bubble label.status {
    font-size: 11px;
    font-weight: 700;
    color: #B8B8B8;
}
.freefall-bubble.error label.status { color: #FFAAA8; }
.freefall-drawer label.detail, .freefall-bubble label.detail {
    font-size: 12px;
    color: #B0B0B0;
}
.freefall-pill button, .freefall-drawer button {
    border: none;
    border-radius: 12px;
    background: #1A1A1A;
    box-shadow: none;
    color: #C7C7C7;
    min-width: 25px;
    min-height: 25px;
    padding: 2px;
    font-size: 11px;
}
.freefall-pill button:hover,
.freefall-pill button:active,
.freefall-drawer button:hover,
.freefall-drawer button:active {
    background: #2A2A2A;
    color: #F2F2F2;
}
.freefall-pill button.stop {
    background-color: #F2F2F2;
    color: #0E0E0E;
    border-radius: 20px;
    padding: 5px;
    min-width: 21px;
    min-height: 21px;
}
.freefall-pill button.stop:hover { background-color: #D5D5D5; color: #0E0E0E; }
.freefall-drawer button.primary {
    color: #0E0E0E;
    background: #F2F2F2;
}
.freefall-drawer button.primary:hover { background-color: #D5D5D5; color: #0E0E0E; }
.freefall-drawer entry {
    background-color: #1A1A1A;
    border: 0;
    border-radius: 13px;
    padding: 2px 3px;
    color: #F2F2F2;
    caret-color: #F2F2F2;
    box-shadow: none;
    min-height: 20px;
}
.freefall-drawer entry selection { background-color: #F2F2F2; color: #0E0E0E; }

.freefall-bubble label.transcript { color: #E6E6E6; }
.freefall-drawer label.activity-badge {
    border: 1px solid #363636;
    border-radius: 9px;
    padding: 2px 6px;
    color: #D9D9D9;
    font-size: 11px;
}
.freefall-drawer .task {
    background-color: #1A1A1A;
    border-radius: 8px;
    padding: 3px 6px;
}
.freefall-drawer .task.current { background-color: #2A2A2A; }
.freefall-drawer .task .detail { font-size: 11px; }
.freefall-drawer button.text-control { padding: 2px 7px; }
.freefall-pill button:focus, .freefall-drawer button:focus, .freefall-drawer entry:focus {
    box-shadow: inset 0 0 0 1px #BEBEBE;
}
button.freefall-strip, .freefall-pill button.freefall-grip {
    background-color: transparent;
    background-image: none;
    border: none;
    box-shadow: none;
    padding: 0;
    min-width: 0;
    min-height: 0;
}
button.freefall-strip:focus, .freefall-pill button.freefall-grip:focus {
    box-shadow: inset 0 0 0 1px #BEBEBE;
}
"""

RECORDING = (0xD7 / 255, 0x19 / 255, 0x21 / 255)
FOREGROUND = (0xF2 / 255,) * 3
TILE = (0x1A / 255,) * 3
BACKGROUND = (0x0E / 255,) * 3
MUTED = (0x8C / 255,) * 3
PLACEMENTS = ("center", "bottom", "right", "left")
EDGE_MARGIN = 14
IDLE_HOVER_MS = 420
BUBBLE_WIDTH = 352


STATES = {
    "ready": ("Freefall", RECORDING),
    "listening": ("Listening", RECORDING),
    "thinking": ("Thinking", FOREGROUND),
    "working": ("Working", FOREGROUND),
    "done": ("Freefall", FOREGROUND),
    "error": ("Needs attention", RECORDING),
    "paused": ("Mic off", MUTED),
}


class Overlay:
    """The coordinator owns state, timing and callbacks; GTK owns presentation."""

    def __init__(self, on_stop, on_pause, on_settings, on_submit=None):
        self.state = "ready"
        self._level = 0.0
        self._display_level = 0.0
        self._animation = None
        self._idle_timer = None
        self._hover_timer = None
        self._idle_compact = False
        self._tucked = False
        self._pointer_inside = False
        self._closed = False
        self._capture_hidden = False
        self._mic_paused = False
        self._typing = False
        self._minimized = False
        self._followup_active = False
        self.on_typing = None
        self.on_typing_cancel = None
        self.on_minimize = None
        self.on_memory = None
        self.on_session = None
        self._on_submit = on_submit
        self._snap = "center"
        self._drag_origin = None
        self._tasks_open = False
        self._controls_open = False
        self._task_state = ("", (), (), False)

        self.window = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.window.set_title("Freefall Voice")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_accept_focus(False)
        self.window.set_focus_on_map(False)
        self.window.set_skip_taskbar_hint(True)
        self.window.set_skip_pager_hint(True)
        self.window.set_app_paintable(True)
        self.window.get_style_context().add_class("freefall-voice")
        screen = self.window.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None:
            self.window.set_visual(visual)
        self.window.connect("draw", self._clear_background)
        self.window.connect("delete-event", lambda *_: True)
        self.window.connect("size-allocate", self._window_allocated)
        self.window.connect("map-event", self._window_mapped)
        self.window.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        self.window.connect("enter-notify-event", self._pointer_entered)
        self.window.connect("leave-notify-event", self._pointer_left)
        self.window.connect("key-press-event", self._key_pressed)
        self.window.connect("focus-out-event", self._composer_focus_lost)

        display = self.window.get_display()
        self._x11 = GdkX11 is not None and isinstance(display, GdkX11.X11Display)
        self.layer_shell = GtkLayerShell is not None and GtkLayerShell.is_supported()
        if self.layer_shell:
            GtkLayerShell.init_for_window(self.window)
            GtkLayerShell.set_namespace(self.window, "freefall-voice")
            GtkLayerShell.set_layer(self.window, GtkLayerShell.Layer.OVERLAY)
            GtkLayerShell.set_anchor(self.window, GtkLayerShell.Edge.TOP, True)
            self._set_layer_margins()
            GtkLayerShell.set_keyboard_mode(self.window, GtkLayerShell.KeyboardMode.NONE)
        else:
            hint = Gdk.WindowTypeHint.DOCK if self._x11 else Gdk.WindowTypeHint.UTILITY
            self.window.set_type_hint(hint)
            self.window.set_keep_above(True)

        self._style_screen = screen
        self._css = Gtk.CssProvider()
        self._css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, self._css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        self.stack = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.stack.connect_after("size-allocate", self._stack_allocated)
        self.window.add(self.stack)
        self.pill = Gtk.Box(spacing=5)
        self.pill.get_style_context().add_class("freefall-pill")

        self.strip = Gtk.Button()
        self.strip.get_style_context().add_class("freefall-strip")
        self.strip.set_halign(Gtk.Align.CENTER)
        self.strip.set_relief(Gtk.ReliefStyle.NONE)
        self.strip.set_focus_on_click(False)
        strip_mark = Gtk.DrawingArea()
        strip_mark.set_size_request(34, 8)
        strip_mark.connect("draw", self._draw_strip)
        self.strip.add(strip_mark)
        self.strip.connect("clicked", lambda *_: self._toggle_controls())
        self.stack.pack_start(self.strip, False, False, 0)
        self.stack.pack_start(self.pill, False, False, 0)

        self.mark = Gtk.DrawingArea()
        self.mark.set_size_request(28, 28)
        self.mark.connect("draw", self._draw_mark)
        self.grip = Gtk.Button()
        self.grip.get_style_context().add_class("freefall-grip")
        self.grip.set_halign(Gtk.Align.CENTER)
        self.grip.set_relief(Gtk.ReliefStyle.NONE)
        self.grip.set_focus_on_click(False)
        self.grip.add(self.mark)
        self.grip.connect("clicked", lambda *_: self._toggle_controls())
        self.drag = Gtk.GestureDrag.new(self.grip)
        self.drag.set_button(1)
        self.drag.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.drag.connect("drag-begin", self._drag_begin)
        self.drag.connect("drag-update", self._drag_update)
        self.drag.connect("drag-end", self._drag_end)
        self.pill.pack_start(self.grip, False, False, 0)

        self.wave = Gtk.DrawingArea()
        self.wave.set_size_request(34, 28)
        self.wave.connect("draw", self._draw_wave)
        self.wave.set_no_show_all(True)
        self.pill.pack_start(self.wave, False, False, 0)

        self.stop = self._button("Stop", "media-playback-stop-symbolic", "stop", on_stop, "Stop the current request")
        self.pause = self._button(
            "Pause mic", "audio-input-microphone-symbolic", "", on_pause, "Pause wake-word listening"
        )
        self.type_button = self._button(
            "Type a request", "input-keyboard-symbolic", "", self._toggle_typing, "Switch to typing"
        )
        self.memory_button = self._button(
            "Memory and voice", "avatar-default-symbolic", "", self._open_memory, "Memory & voice"
        )
        self.memory_button.set_no_show_all(True)
        self.settings = self._button("Settings", "emblem-system-symbolic", "", on_settings, "Open Freefall settings")
        self.activity_button = self._button(
            "Session activity", "view-list-symbolic", "", self._toggle_tasks, "Show session activity"
        )
        self.activity_badge = Gtk.Label(xalign=0)
        self.activity_badge.get_style_context().add_class("activity-badge")
        self.minimize = self._button("Minimize", "go-up-symbolic", "", self._minimize, "Minimize Freefall")
        self.stop.set_no_show_all(True)
        self.pill.pack_start(self.pause, False, False, 0)
        self.pill.pack_start(self.stop, False, False, 0)

        self.tools = Gtk.Box(spacing=5)
        self.tools.get_style_context().add_class("freefall-drawer")
        for button in (
            self.activity_badge,
            self.type_button,
            self.activity_button,
            self.memory_button,
            self.settings,
            self.minimize,
        ):
            self.tools.pack_start(button, False, False, 0)
        self.tools.show_all()
        self.tools.set_no_show_all(True)
        self.stack.pack_start(self.tools, False, False, 0)

        self.input_row = Gtk.Box(spacing=6)
        self.input_row.set_no_show_all(True)
        self.input_row.get_style_context().add_class("freefall-drawer")
        self.entry = Gtk.Entry()
        self.entry.set_placeholder_text("Ask Freefall…")
        self.entry.set_tooltip_text("Press Escape to close the composer")
        self.entry.set_width_chars(18)
        self.entry.set_max_width_chars(30)
        self.entry.get_accessible().set_name("Request")
        self.entry.connect("activate", lambda *_: self._submit_typed())
        self.send = self._button("Send request", "go-up-symbolic", "primary", self._submit_typed, "Send request")
        self.input_row.pack_start(self.entry, True, True, 0)
        self.input_row.pack_start(self.send, False, False, 0)
        self.stack.pack_start(self.input_row, False, False, 0)
        self.entry.show()
        self.send.show()

        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.body.set_no_show_all(True)
        self.stack.pack_start(self.body, False, False, 0)
        self.tail = Gtk.DrawingArea()
        self.tail.set_size_request(20, 7)
        self.tail.set_halign(Gtk.Align.CENTER)
        self.tail.connect("draw", self._draw_bubble_tail)
        self.body.pack_start(self.tail, False, False, 0)
        self.bubble = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.bubble.get_style_context().add_class("freefall-bubble")
        self.bubble.set_size_request(BUBBLE_WIDTH, -1)
        self.body.pack_start(self.bubble, False, False, 0)
        self.status = Gtk.Label(xalign=0)
        self.status.get_style_context().add_class("status")
        self.bubble.pack_start(self.status, False, False, 0)
        self.message = self._label()
        self.detail = self._label()
        self.transcript = Gtk.Label(xalign=0)
        self.transcript.set_line_wrap(True)
        self.transcript.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.transcript.set_width_chars(24)
        self.transcript.set_max_width_chars(36)
        self.transcript.get_style_context().add_class("transcript")
        self.transcript.get_accessible().set_name("Tentative transcript")
        self.transcript.connect("notify::label", self._transcript_changed)
        self.detail.get_style_context().add_class("detail")
        # Keep arbitrary length responses usable inside a compact upper overlay.
        self.scroll = Gtk.ScrolledWindow()
        self.scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self.scroll.set_shadow_type(Gtk.ShadowType.NONE)
        self.scroll.set_min_content_height(0)
        self.scroll.set_max_content_height(150)
        self.scroll.set_propagate_natural_height(True)
        contents = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        contents.pack_start(self.message, False, False, 0)
        contents.pack_start(self.detail, False, False, 0)
        contents.pack_start(self.transcript, False, False, 0)
        self.scroll.add(contents)
        self.bubble.pack_start(self.scroll, False, False, 0)
        self.tail.show()
        self.bubble.show_all()
        self._build_activity()
        self._arrange_surfaces()
        self.window.show_all()
        self._set_ready_compact(True)
        self.show("ready")

    def _build_activity(self):
        self.activity = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        self.activity.get_style_context().add_class("freefall-drawer")
        self.stack.pack_start(self.activity, False, False, 0)

        self.task_rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        task_scroll = Gtk.ScrolledWindow()
        task_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        task_scroll.set_min_content_height(0)
        task_scroll.set_max_content_height(170)
        task_scroll.set_propagate_natural_height(True)
        task_scroll.add(self.task_rows)
        self.activity.pack_start(task_scroll, False, False, 0)

        self.session_controls = Gtk.Box(spacing=4)
        self.activity.pack_start(self.session_controls, False, False, 0)
        self.session_pause = self._session_button("Pause tasks", self._toggle_session_pause)
        self.session_controls.pack_start(self.session_pause, False, False, 0)
        self.skip = self._session_button("Skip task", lambda: self._session_action("skip"))
        self.session_controls.pack_start(self.skip, False, False, 0)
        self.clear_queue = self._session_button("Clear queue", lambda: self._session_action("clear_queue"))
        self.session_controls.pack_start(self.clear_queue, False, False, 0)
        self.end = self._session_button("End session", lambda: self._session_action("end"))
        self.session_controls.pack_end(self.end, False, False, 0)

        position_row = Gtk.Box(spacing=4)
        self.activity.pack_start(position_row, False, False, 0)
        self.move_button = self._session_button("Move overlay", self._cycle_position)
        self.move_button.set_tooltip_text("Move Freefall to the next screen edge")
        position_row.pack_start(self.move_button, False, False, 0)
        self.position_label = Gtk.Label(label="Top center", xalign=0)
        self.position_label.get_style_context().add_class("detail")
        position_row.pack_start(self.position_label, True, True, 0)
        self.activity.show_all()
        self.activity.set_no_show_all(True)
        self.activity.hide()

    @staticmethod
    def _session_button(label, callback):
        button = Gtk.Button(label=label)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_focus_on_click(False)
        button.get_style_context().add_class("text-control")
        button.connect("clicked", lambda *_: callback())
        return button

    def _session_action(self, action):
        if self.on_session is not None:
            self.on_session(action)
        if action == "end":
            self._tasks_open = False
            self._set_ready_compact(self._idle_compact)

    def _toggle_session_pause(self):
        self._session_action("resume" if self._task_state[3] else "pause")

    def _toggle_tasks(self):
        self._tasks_open = not self._tasks_open
        if self._tasks_open:
            self._cancel_idle_timer()
            self._render_tasks()
        self._set_ready_compact(False)
        if not self._tasks_open:
            self._schedule_idle_collapse()

    def tasks(self, active: str, queued: list[str], recent: list[str], paused: bool):
        """Update visible, session-local task summaries from the coordinator."""
        if self._closed:
            return
        # Ellipsize each row. Keep a fixed ceiling for the activity drawer.
        state = (
            (active or "")[:240],
            tuple(item[:240] for item in queued),
            tuple(item[:240] for item in recent[-3:]),
            bool(paused),
        )
        if state == self._task_state:
            return
        self._task_state = state
        if self._tasks_open:
            self._render_tasks()
        self._update_controls()

    def _render_tasks(self):
        for widget in self.task_rows.get_children():
            self.task_rows.remove(widget)
        active, queued, recent, paused = self._task_state
        if active:
            self._add_task_row("Active", active, current=True)
        for item in queued[:5]:
            self._add_task_row("Queued", item)
        if len(queued) > 5:
            self._add_task_row("Queued", f"{len(queued) - 5} more")
        for item in reversed(recent):
            self._add_task_row("Recent", item)
        if not (active or queued or recent):
            empty = Gtk.Label(label="No tasks in this session", xalign=0)
            empty.get_style_context().add_class("detail")
            self.task_rows.pack_start(empty, False, False, 0)
        self.task_rows.show_all()
        self.session_controls.set_visible(self.on_session is not None)
        self.session_pause.set_label("Resume tasks" if paused else "Pause tasks")
        self.skip.set_sensitive(bool(active))
        self.clear_queue.set_sensitive(bool(queued))

    def _add_task_row(self, status, text, *, current=False):
        row = Gtk.Box(spacing=8)
        row.get_style_context().add_class("task")
        if current:
            row.get_style_context().add_class("current")
        state = Gtk.Label(label=status, xalign=0)
        state.get_style_context().add_class("detail")
        title = Gtk.Label(label=" ".join(text.split()), xalign=0)
        title.set_ellipsize(Pango.EllipsizeMode.END)
        title.set_max_width_chars(34)
        title.set_tooltip_text(text)
        row.pack_start(state, False, False, 0)
        row.pack_start(title, True, True, 0)
        self.task_rows.pack_start(row, False, False, 0)

    def _update_task_badge(self):
        _, queued, _, paused = self._task_state
        caption = "Tasks paused" if paused else (f"{len(queued)} queued" if queued else "")
        self.activity_badge.set_text(caption)
        self.activity_badge.set_visible(self._controls_open and not self._typing and bool(caption))
        self.activity_button.set_tooltip_text("Hide session activity" if self._tasks_open else "Show session activity")

    def _cancel_idle_timer(self):
        if self._idle_timer is not None:
            GLib.source_remove(self._idle_timer)
            self._idle_timer = None

    def _cancel_hover_timer(self):
        if self._hover_timer is not None:
            GLib.source_remove(self._hover_timer)
            self._hover_timer = None

    def _hover_reveal(self):
        self._hover_timer = None
        if self._tucked and self._pointer_inside and not self._closed and not self._capture_hidden:
            # Start the collapse timer even when the compositor does not emit a
            # leave event as the indicator moves away from the edge.
            self._pointer_inside = False
            self._minimized = False
            self._controls_open = False
            self._set_ready_compact(False)
            self._schedule_idle_collapse()
        return GLib.SOURCE_REMOVE

    def _can_idle_collapse(self):
        return (
            not self._closed
            and not self._typing
            and not self._tasks_open
            and not self._pointer_inside
            and (self.state in {"ready", "paused"} or self._minimized)
        )

    def _schedule_idle_collapse(self, milliseconds=4000):
        self._cancel_idle_timer()
        if self._can_idle_collapse():
            self._idle_timer = GLib.timeout_add(milliseconds, self._collapse_ready)

    def _collapse_ready(self):
        self._idle_timer = None
        if self._can_idle_collapse():
            self._controls_open = False
            self._set_ready_compact(True)
        return GLib.SOURCE_REMOVE

    def _can_stop(self):
        return self.state in {"listening", "thinking", "working"} or self._followup_active

    def _set_ready_compact(self, collapsed):
        self._idle_compact = collapsed
        self.pill.set_visible(not collapsed or self._can_stop())
        tucked = collapsed and not self._can_stop()
        self.strip.set_visible(tucked)
        if tucked != self._tucked:
            self._tucked = tucked
            self._cancel_hover_timer()
            if self.layer_shell:
                self._set_layer_margins()
        name = "Hide Freefall controls" if self._controls_open else "Show Freefall controls"
        mic = "microphone off" if self._mic_paused else "microphone on"
        accessible = self.grip.get_accessible()
        accessible.set_name(f"{name}, {mic}")
        accessible.set_description("Activate to toggle controls. Drag to move the overlay.")
        self.strip.get_accessible().set_name(f"Show Freefall controls, {mic}")
        self._update_controls()
        self.stop.set_visible(self._can_stop())
        self.wave.set_visible(not self._typing and self._wave_active())
        self._update_animation()
        self._update_body()
        self.input_row.set_visible(not collapsed and self._typing)
        self.activity.set_visible(not collapsed and self._tasks_open and not self._typing)
        self._resize_panel()
        self.mark.queue_draw()
        self.strip.queue_draw()

    def _transcript_changed(self, *_):
        if self.state == "listening" and self.transcript.get_visible() != bool(self.transcript.get_text()):
            self._update_body()
            self._resize_panel()

    def _update_body(self):
        self.transcript.set_visible(
            not self._idle_compact
            and not self._typing
            and not self._mic_paused
            and self.state == "listening"
            and bool(self.transcript.get_text())
        )
        has_feedback = bool(self.message.get_text() or self.detail.get_text() or self.transcript.get_visible())
        self.body.set_visible(
            not self._idle_compact and not self._typing and (has_feedback or self.state == "thinking")
        )
        self.status.set_visible(self.state in {"thinking", "working", "error"} and not self.transcript.get_visible())
        self.scroll.set_visible(has_feedback)

    def _resize_panel(self):
        self.window.resize(1, 1)
        self._update_input_region()

    def _update_controls(self):
        tools = not self._idle_compact and not self._typing and self._controls_open
        self.tools.set_visible(tools or self._typing)
        self.type_button.set_visible(tools and self._on_submit is not None)
        self.activity_button.set_visible(tools)
        self.memory_button.set_visible(
            tools and self.on_memory is not None and self.state in {"ready", "paused", "done", "error"}
        )
        self.settings.set_visible(tools)
        self.pause.set_visible(not self._typing)
        self.minimize.set_visible(tools or self._typing)
        self._update_task_badge()

    def _open_memory(self):
        if (
            not self._closed
            and not self._typing
            and self.on_memory is not None
            and self.state in {"ready", "paused", "done", "error"}
        ):
            self.on_memory()

    def _pointer_entered(self, _widget, event):
        # A pointer traveling across the bar should not expand it over the tabs.
        if event.detail != Gdk.NotifyType.INFERIOR:
            self._pointer_inside = True
            self._cancel_idle_timer()
            if self._tucked and self._hover_timer is None:
                self._hover_timer = GLib.timeout_add(IDLE_HOVER_MS, self._hover_reveal)
        return False

    def _pointer_left(self, _widget, event):
        if event.detail != Gdk.NotifyType.INFERIOR:
            self._pointer_inside = False
            self._cancel_hover_timer()
            if not self._idle_compact:
                self._schedule_idle_collapse(900)
        return False

    def _toggle_controls(self):
        if self._idle_compact or not self._controls_open:
            self._controls_open = True
            self._minimized = False
            self._set_ready_compact(False)
            self._schedule_idle_collapse()
        else:
            self._controls_open = False
            self._tasks_open = False
            self._set_ready_compact(False)
            self._schedule_idle_collapse()

    def _set_keyboard(self, typing):
        if typing == self.window.get_accept_focus():
            return
        timestamp = Gtk.get_current_event_time()
        self.window.set_accept_focus(typing)
        if self.layer_shell:
            # ON_DEMAND cannot grant focus for the click that already arrived
            # while the passive surface had keyboard interactivity disabled.
            mode = GtkLayerShell.KeyboardMode.EXCLUSIVE if typing else GtkLayerShell.KeyboardMode.NONE
            GtkLayerShell.set_keyboard_mode(self.window, mode)
        elif self._x11:
            # A passive dock stays outside click-to-focus. Several window managers
            # read the input hint when they first manage a native window, so let
            # GTK recreate it for an explicitly invoked composer.
            was_visible = self.window.get_visible()
            self.window.hide()
            self.window.unrealize()
            self.window.set_focus_on_map(typing)
            hint = Gdk.WindowTypeHint.DIALOG if typing else Gdk.WindowTypeHint.DOCK
            self.window.set_type_hint(hint)
            if was_visible:
                self.window.show()
        if typing:
            self.entry.grab_focus()
            self.window.present_with_time(timestamp)
        else:
            self.window.set_focus(None)

    def _toggle_typing(self):
        if self._typing:
            self._close_input()
            self._set_ready_compact(False)
            self._schedule_idle_collapse()
        elif self._on_submit is not None:
            if self.on_typing is not None:
                self.on_typing()
            self._cancel_idle_timer()
            self.transcript.set_text("")
            self._typing = True
            self._minimized = False
            self._set_ready_compact(False)
            self._set_keyboard(True)

    def _close_input(self, *, submitted=False):
        was_typing = self._typing
        self._typing = False
        self.entry.set_text("")
        self._set_keyboard(False)
        self.input_row.hide()
        if was_typing and not submitted and self.on_typing_cancel is not None:
            self.on_typing_cancel()

    def _composer_focus_lost(self, _widget, _event):
        if self._typing:
            self._toggle_typing()
        return False

    def capture(self, active: bool, *, reveal: bool = True) -> bool:
        """Keep the companion outside a native capture until the caller releases it."""
        if self._closed or (active and self._typing):
            return False
        if active == self._capture_hidden:
            return True
        self._capture_hidden = active
        if active:
            self._pointer_inside = False
            self._cancel_hover_timer()
            self._update_controls()
            self.window.hide()
            self.window.get_display().sync()
        elif reveal:
            self.window.show()
        self._update_animation()
        return True

    def close_input_for_lock(self):
        """Discard any unfinished request and relinquish keyboard focus on session lock."""
        if self._closed:
            return
        self._close_input()
        self.transcript.set_text("")
        self.message.set_text("")
        self.detail.set_text("")
        self._tasks_open = False
        self._controls_open = False
        self.tasks("", [], [], False)
        self._render_tasks()
        self._set_ready_compact(True)

    def _submit_typed(self):
        if not self._typing or self._on_submit is None:
            return
        text = self.entry.get_text().strip()
        if text:
            self._close_input(submitted=True)
            self._controls_open = False
            self._set_ready_compact(False)
            self._schedule_idle_collapse()
            self._on_submit(text)

    def _minimize(self):
        if self.on_minimize is not None:
            self.on_minimize()
        self._close_input()
        self.transcript.set_text("")
        self._minimized = True
        self._tasks_open = False
        self._controls_open = False
        self._cancel_idle_timer()
        self._set_ready_compact(True)

    def _key_pressed(self, _widget, event):
        if self._typing and event.keyval == Gdk.KEY_Escape:
            self._toggle_typing()
            return True
        return False

    def _drag_begin(self, _gesture, _x, _y):
        self._drag_origin = self._pointer_root() if self._x11 else None

    @staticmethod
    def _pointer_root():
        event = Gtk.get_current_event()
        if event is not None:
            has_coords, x, y = event.get_root_coords()
            if has_coords:
                return x, y
        return None

    def _drag_offset(self, delta_x, delta_y):
        if self._drag_origin is not None:
            point = self._pointer_root()
            if point is not None:
                return point[0] - self._drag_origin[0], point[1] - self._drag_origin[1]
        return delta_x, delta_y

    def _drag_update(self, gesture, delta_x, delta_y):
        x, y = self._drag_offset(delta_x, delta_y)
        if max(abs(x), abs(y)) > 40:
            gesture.set_state(Gtk.EventSequenceState.CLAIMED)

    def _drag_end(self, _gesture, delta_x, delta_y):
        delta_x, delta_y = self._drag_offset(delta_x, delta_y)
        self._drag_origin = None
        if max(abs(delta_x), abs(delta_y)) <= 40:
            return
        if abs(delta_y) > abs(delta_x):
            self._place("bottom" if delta_y > 0 else "center")
        else:
            self._place("right" if delta_x > 0 else "left")

    def _cycle_position(self):
        index = PLACEMENTS.index(self._snap)
        self._place(PLACEMENTS[(index + 1) % len(PLACEMENTS)])

    def _place(self, position):
        self._snap = position
        self._arrange_surfaces()
        self.position_label.set_text(
            {
                "center": "Top center",
                "bottom": "Bottom center",
                "right": "Top right",
                "left": "Top left",
            }[position]
        )
        if self.layer_shell:
            for edge, active in (
                (GtkLayerShell.Edge.LEFT, position == "left"),
                (GtkLayerShell.Edge.RIGHT, position == "right"),
                (GtkLayerShell.Edge.TOP, position != "bottom"),
                (GtkLayerShell.Edge.BOTTOM, position == "bottom"),
            ):
                GtkLayerShell.set_anchor(self.window, edge, active)
            self._set_layer_margins()
        else:
            self._window_allocated(self.window, self.window.get_allocation())

    def _arrange_surfaces(self):
        alignment = {"left": Gtk.Align.START, "right": Gtk.Align.END}.get(self._snap, Gtk.Align.CENTER)
        surfaces = (self.strip, self.pill, self.body, self.tools, self.input_row, self.activity)
        order = reversed(surfaces) if self._snap == "bottom" else surfaces
        for index, widget in enumerate(order):
            widget.set_halign(alignment)
            self.stack.reorder_child(widget, index)
        self.body.reorder_child(self.tail, 1 if self._snap == "bottom" else 0)
        self.tail.set_halign(alignment)
        self.tail.set_margin_start(31 if self._snap == "left" else 0)
        self.tail.set_margin_end(31 if self._snap == "right" else 0)
        self.tail.queue_draw()

    def _set_layer_margins(self):
        # A tucked strip touches the physical edge, even beside a reserved bar.
        # The active panel keeps its usual clearance from desktop panels.
        GtkLayerShell.set_exclusive_zone(self.window, -1 if self._tucked else 0)
        vertical = 0 if self._tucked else EDGE_MARGIN
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.TOP, vertical)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.BOTTOM, vertical)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.LEFT, EDGE_MARGIN)
        GtkLayerShell.set_margin(self.window, GtkLayerShell.Edge.RIGHT, EDGE_MARGIN)

    @staticmethod
    def _button(label, icon_name, css_class, callback, tooltip):
        button = Gtk.Button()
        Overlay._button_icon(button, label, icon_name)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_focus_on_click(False)
        button.set_tooltip_text(tooltip)
        if css_class:
            button.get_style_context().add_class(css_class)
        button.connect("clicked", lambda *_: callback())
        return button

    @staticmethod
    def _button_icon(button, label, icon_name):
        button.set_image(Gtk.Image.new_from_icon_name(icon_name, Gtk.IconSize.MENU))
        button.set_always_show_image(True)
        button.get_accessible().set_name(label)

    @staticmethod
    def _label():
        label = Gtk.Label(xalign=0, yalign=0)
        label.set_line_wrap(True)
        label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        label.set_width_chars(24)
        label.set_max_width_chars(36)
        return label

    @staticmethod
    def _clear_background(_widget, cr):
        cr.save()
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.restore()
        return False

    def _window_mapped(self, widget, _event):
        self._window_allocated(widget, widget.get_allocation())
        return False

    @staticmethod
    def _add_rounded_region(region, x, y, width, height, radius):
        radius = min(radius, width // 2, height // 2)
        region.union(cairo.RectangleInt(x + radius, y, max(1, width - 2 * radius), height))
        region.union(cairo.RectangleInt(x, y + radius, width, max(1, height - 2 * radius)))
        for row in range(radius):
            inset = max(0, math.ceil(radius - math.sqrt(max(0, radius**2 - (radius - row - 0.5) ** 2))))
            span = max(1, width - 2 * inset)
            region.union(cairo.RectangleInt(x + inset, y + row, span, 1))
            region.union(cairo.RectangleInt(x + inset, y + height - row - 1, span, 1))

    def _stack_allocated(self, _stack, _allocation):
        self._update_input_region()

    def _update_input_region(self):
        surface = self.window.get_window()
        if surface is None:
            return
        # Rounded corners and any unused window space belong to the underlying app.
        region = cairo.Region()
        for child, radius in (
            (self.strip, 4),
            (self.pill, 21),
            (self.bubble, 15),
            (self.tools, 16),
            (self.input_row, 16),
            (self.activity, 16),
        ):
            if not child.get_mapped():
                continue
            coords = child.translate_coordinates(self.window, 0, 0)
            if coords is None or (len(coords) == 3 and not coords[0]):
                continue
            x, y = coords[-2:]
            self._add_rounded_region(region, x, y, child.get_allocated_width(), child.get_allocated_height(), radius)
        surface.input_shape_combine_region(region, 0, 0)

    def _window_allocated(self, widget, allocation):
        self._update_input_region()
        surface = widget.get_window()
        width, height = allocation.width, allocation.height
        if surface is None or width < 1 or height < 1:
            return
        if not self.layer_shell:
            display = widget.get_display()
            monitor = display.get_primary_monitor()
            if monitor is None:
                monitor = display.get_monitor(0)
            if monitor is not None:
                bounds = monitor.get_geometry()
                left = bounds.x + (bounds.width - width) // 2
                if self._snap == "left":
                    left = bounds.x + EDGE_MARGIN
                elif self._snap == "right":
                    left = bounds.x + bounds.width - width - EDGE_MARGIN
                margin = 0 if self._tucked else EDGE_MARGIN
                top = bounds.y + (bounds.height - height - margin if self._snap == "bottom" else margin)
                if self._x11 and not widget.get_accept_focus():
                    # The window manager does not place a passive X11 dock.
                    surface.move(left, top)
                else:
                    widget.move(left, top)

    def _draw_strip(self, widget, cr):
        x = widget.get_allocated_width() / 2
        y = widget.get_allocated_height() / 2
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_source_rgba(*BACKGROUND, 0.9)
        cr.move_to(x - 12, y)
        cr.line_to(x + 12, y)
        cr.set_line_width(7)
        cr.stroke()
        cr.set_source_rgba(*FOREGROUND, 0.65)
        cr.move_to(x - 8, y)
        cr.line_to(x + 2, y)
        cr.set_line_width(2)
        cr.stroke()
        cr.arc(x + 8, y, 1.65, 0, math.tau)
        cr.set_source_rgb(*(MUTED if self._mic_paused else RECORDING))
        cr.fill()
        return False

    def _draw_bubble_tail(self, widget, cr):
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        bottom = self._snap == "bottom"
        base = 0 if bottom else height
        tip = height - 1 if bottom else 1
        middle = width / 2
        cr.move_to(1, base)
        cr.line_to(middle, tip)
        cr.line_to(width - 1, base)
        cr.set_source_rgb(0x15 / 255, 0x15 / 255, 0x15 / 255)
        cr.fill_preserve()
        cr.set_source_rgb(0x34 / 255, 0x34 / 255, 0x34 / 255)
        cr.set_line_width(1)
        cr.stroke()
        return False

    def _draw_mark(self, widget, cr):
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        scale = min(width, height) / 28
        cr.translate((width - 28 * scale) / 2, (height - 28 * scale) / 2)
        cr.scale(scale, scale)
        accent = MUTED if self._mic_paused else STATES[self.state][1]
        cr.arc(14, 14, 13, 0, math.tau)
        cr.set_source_rgb(*TILE)
        cr.fill()
        # Freefall's upward arrow, kept distinct from text glyphs.
        cr.move_to(14, 5)
        cr.line_to(21, 15)
        cr.line_to(16.1, 13.9)
        cr.line_to(14, 23)
        cr.line_to(11.9, 13.9)
        cr.line_to(7, 15)
        cr.close_path()
        cr.set_source_rgb(*FOREGROUND)
        cr.fill()
        cr.arc(23, 23, 4, 0, math.tau)
        cr.set_source_rgb(*BACKGROUND)
        cr.fill()
        cr.arc(23, 23, 2.6, 0, math.tau)
        cr.set_source_rgb(*accent)
        cr.fill()
        return False

    def _draw_wave(self, widget, cr):
        width, height = widget.get_allocated_width(), widget.get_allocated_height()
        center = height / 2
        cr.set_source_rgb(*FOREGROUND)
        phase = time.monotonic() * 9
        for index in range(7):
            amplitude = 2.0 + 10.0 * self._display_level * (0.35 + 0.65 * abs(math.sin(phase + index * 2.1)))
            x = (index + 1) * width / 8
            for row in range(-2, 3):
                offset = row * 4.5
                if abs(offset) <= amplitude:
                    cr.new_sub_path()
                    cr.arc(x, center + offset, 1.25, 0, math.tau)
            cr.fill()
        return False

    def _wave_active(self):
        return not self._mic_paused and (self.state == "listening" or self._followup_active)

    def _animate_wave(self):
        return not self._typing and not self._capture_hidden and self._wave_active()

    def _tick(self):
        if self._closed or not self._animate_wave():
            self._animation = None
            return GLib.SOURCE_REMOVE
        smoothing = 0.42 if self._level > self._display_level else 0.24
        self._display_level += (self._level - self._display_level) * smoothing
        self.wave.queue_draw()
        return GLib.SOURCE_CONTINUE

    def level(self, value):
        self._level = max(0.0, min(1.0, float(value)))

    def _update_animation(self):
        if self._animate_wave():
            if self._animation is None:
                self._animation = GLib.timeout_add(40, self._tick)
        else:
            if self._animation is not None:
                GLib.source_remove(self._animation)
                self._animation = None
            self._level = 0.0
            self._display_level = 0.0

    def followup(self, active):
        if self._closed or active == self._followup_active:
            return
        self._followup_active = active
        if active and self.state not in {"listening", "thinking", "working"}:
            self.stop.set_tooltip_text("Stop and return to wake-word standby")
        else:
            self.stop.set_tooltip_text("Stop the current request")
        collapsed = self._minimized or (self._idle_compact and not active)
        self._set_ready_compact(collapsed)

    def preview(self, text):
        """Display a tentative transcript while listening without changing state."""
        if (
            self._closed
            or self._typing
            or self._minimized
            or self._mic_paused
            or self.state != "listening"
            or not isinstance(text, str)
        ):
            return
        # Prefer the latest complete words. The enclosing scroll view caps
        # the height when the preview wraps to more than a few lines.
        words = text.split()
        tail = []
        remaining = 140
        for word in reversed(words):
            if len(word) > remaining:
                break
            tail.append(word)
            remaining -= len(word) + 1
        text = " ".join(reversed(tail))
        if not text and words:
            text = words[-1][:139] + "…"
        if text:
            self.status.set_text(STATES["listening"][0])
        if self.transcript.get_text() != text:
            self.transcript.set_text(text)

    def show(self, state, text="", detail="", *, mic_paused=None):
        if self._closed:
            return
        if state not in STATES:
            raise ValueError(f"Unknown overlay state {state}")
        self._cancel_idle_timer()
        if state in {"ready", "paused", "listening", "error"}:
            self._minimized = False
        self.transcript.set_text("")
        self.state = state
        if mic_paused is not None:
            self._mic_paused = bool(mic_paused)
        elif state in {"ready", "paused"}:
            self._mic_paused = state == "paused"
        pause_label = "Resume mic" if self._mic_paused else "Pause mic"
        pause_icon = "microphone-sensitivity-muted-symbolic" if self._mic_paused else "audio-input-microphone-symbolic"
        self._button_icon(self.pause, pause_label, pause_icon)
        self.pause.set_tooltip_text("Resume wake-word listening" if self._mic_paused else "Pause wake-word listening")
        self.status.set_text(STATES[state][0])
        style = self.bubble.get_style_context()
        if state == "error":
            style.add_class("error")
        else:
            style.remove_class("error")
        if state == "listening" and str(text).casefold().strip(" .") == "listening to your request":
            self.status.set_text("Listening")
            text = ""
            if str(detail).casefold().startswith("speak naturally"):
                detail = ""
        if state == "thinking" and str(text).casefold().strip(" .") == "understanding your request":
            text = ""
        self.message.set_text(str(text))
        self.detail.set_text(str(detail))
        self.message.set_visible(bool(text))
        self.detail.set_visible(bool(detail))
        standby = state in {"ready", "paused"} and not self._followup_active
        collapsed = (
            (self._minimized or (standby and (self._idle_compact or not self._pointer_inside)))
            and not self._typing
            and not self._tasks_open
        )
        self._set_ready_compact(collapsed)
        if not self._capture_hidden:
            self.window.show()
        if standby or self._minimized:
            self._schedule_idle_collapse()

    def close(self):
        if self._closed:
            return
        self._close_input()
        self.transcript.set_text("")
        self._closed = True
        self._cancel_idle_timer()
        self._cancel_hover_timer()
        if self._animation is not None:
            GLib.source_remove(self._animation)
            self._animation = None
        Gtk.StyleContext.remove_provider_for_screen(self._style_screen, self._css)
        self.window.destroy()
