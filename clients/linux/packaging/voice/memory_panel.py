"""Local settings for the assistant, voice enrollment and conversation data."""

from __future__ import annotations

import os
from pathlib import Path
import shlex

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, Gtk, Pango  # noqa: E402

import preferences  # noqa: E402

CSS = b"""
.memory-panel, dialog.memory-confirm { background: #151515; color: #f2f2f2; font-family: Geist, "Space Grotesk", Sans; }
.memory-panel label, .memory-confirm label { color: #f2f2f2; }
.memory-panel .title { font-weight: 700; font-size: 25px; }
.memory-panel .section-title { font-weight: 600; font-size: 18px; }
.memory-panel .muted { color: #aaa; font-size: 13px; }
.memory-panel .card { background: #1e1e1e; border: 1px solid #343434; border-radius: 12px; padding: 14px; }
.memory-panel .error { color: #ff9a99; }
.memory-panel notebook, .memory-panel notebook > header { background: transparent; border: 0; }
.memory-panel notebook > header tab { background: transparent; padding: 10px 15px; border: 0; border-bottom: 2px solid transparent; box-shadow: none; color: #aaa; }
.memory-panel notebook > header tab label { color: #aaa; }
.memory-panel notebook > header tab:checked { background: transparent; color: #fff; border-bottom: 2px solid #eee; box-shadow: none; }
.memory-panel notebook > header tab:checked label { color: #fff; }
.memory-panel notebook > stack { background: transparent; }
.memory-panel button, .memory-confirm button, .memory-panel entry { background: #242424; border: 1px solid #383838; color: #f2f2f2; border-radius: 8px; padding: 8px 12px; }
.memory-panel spinbutton, .memory-panel spinbutton entry { color: #f2f2f2; caret-color: #f2f2f2; }
.memory-panel button:hover, .memory-confirm button:hover { background: #363636; }
.memory-panel button.primary { background: #f2f2f2; border-color: #f2f2f2; color: #151515; font-weight: 600; }
.memory-panel button.primary label { color: #151515; }
.memory-panel button.primary:hover { background: #d9d9d9; border-color: #d9d9d9; }
.memory-panel button:focus, .memory-panel entry:focus { border-color: #ddd; }
.memory-panel button:disabled { opacity: .50; }
.memory-panel button.danger, .memory-panel button.danger label, .memory-confirm button.danger, .memory-confirm button.danger label { color: #ffaaa8; }
.memory-panel switch { background: #363636; border-color: #555; }
.memory-panel switch:checked { background: #ededed; }
.memory-panel switch slider { background: #171717; border-color: #777; }
.memory-panel scrolledwindow, .memory-panel viewport { background: transparent; border: 0; }
"""


def matching_items(rows, query, fields):
    """Filter current items by plain case-insensitive review text."""
    terms = query.casefold().split()
    return [row for row in rows if all(term in " ".join(row[field] for field in fields).casefold() for term in terms)]


def label(text, style="", *, wrap=True):
    widget = Gtk.Label(xalign=0)
    widget.set_text(text)
    if wrap:
        widget.set_line_wrap(True)
        widget.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        widget.set_max_width_chars(70)
    if style:
        widget.get_style_context().add_class(style)
    return widget


def button(text, callback, style=""):
    widget = Gtk.Button.new_with_label(text)
    if style:
        widget.get_style_context().add_class(style)
    widget.connect("clicked", lambda *_: callback())
    return widget


def column(spacing=10):
    return Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=spacing)


class MemoryPanel:
    def __init__(self, on_close, on_enroll=None, can_enroll=False, *, assistant_only=False):
        self.on_close = on_close
        self.on_enroll = on_enroll
        self.can_enroll = can_enroll
        self.closed = False
        self.confirmation = None

        self.window = Gtk.Window(title="Freefall settings")
        self.window.set_default_size(680, 540)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.get_style_context().add_class("memory-panel")
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_pressed)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            self.window.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )
        self.provider = provider
        self.screen = self.window.get_screen()

        content = column(16)
        content.set_border_width(24)
        self.window.add(content)

        def center_content(_window, allocation):
            # A tiled window can be much wider than its natural preferred size.
            # Adaptive margins preserve a readable column without a hard minimum.
            margin = max(0, (allocation.width - 760) // 2)
            if content.get_margin_start() != margin:
                content.set_margin_start(margin)
                content.set_margin_end(margin)

        self.window.connect("size-allocate", center_content)
        titlebar = Gtk.Box(spacing=12)
        titlebar.pack_start(label("Freefall settings", "title"), True, True, 0)
        close_button = Gtk.Button.new_from_icon_name("window-close-symbolic", Gtk.IconSize.BUTTON)
        close_button.get_accessible().set_name("Close Freefall settings")
        close_button.set_tooltip_text("Close Freefall settings")
        close_button.connect("clicked", lambda *_: self.close())
        titlebar.pack_end(close_button, False, False, 0)
        content.pack_start(titlebar, False, False, 0)
        if assistant_only:
            content.pack_start(
                label("When Freefall is running, use its gear to manage voice, memory and history.", "muted"),
                False,
                False,
                0,
            )
            content.pack_start(self._assistant_page(), True, True, 0)
            return

        import chat_history
        import personal_memory
        import speaker

        self.speaker = speaker
        self.tabs = Gtk.Notebook()
        self.tabs.set_show_border(False)
        content.pack_start(self.tabs, True, True, 0)

        self.voice_page = column(14)
        self.voice_page.set_border_width(12)
        self.tabs.append_page(self.voice_page, label("Voice profile", wrap=False))
        self._voice_refresh()
        self.tabs.append_page(self._review_page(personal_memory, "Memories", ("fact",)), label("Memories", wrap=False))
        self.tabs.append_page(
            self._review_page(chat_history, "History", ("question", "answer")), label("History", wrap=False)
        )
        self.tabs.append_page(self._assistant_page(), label("Assistant", wrap=False))
        self.tabs.set_current_page(0)

    def present(self):
        if not self.closed:
            self.window.show_all()
            self.window.present()

    def close(self):
        if not self.closed:
            self.window.destroy()

    def _destroyed(self, *_):
        if self.closed:
            return
        self.closed = True
        Gtk.StyleContext.remove_provider_for_screen(self.screen, self.provider)
        self.on_close()

    def _key_pressed(self, _, event):
        if event.keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def _can_enroll(self):
        return bool(self.can_enroll() if callable(self.can_enroll) else self.can_enroll)

    def _enroll(self):
        if not self.closed and self._can_enroll():
            self.close()
            self.on_enroll()

    def _confirm(self, title, detail, callback):
        if self.closed or self.confirmation is not None:
            return
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            destroy_with_parent=True,
            message_type=Gtk.MessageType.QUESTION,
            buttons=Gtk.ButtonsType.NONE,
            text=title,
        )
        self.confirmation = dialog
        dialog.get_style_context().add_class("memory-confirm")
        dialog.format_secondary_text(detail)
        dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
        remove = dialog.add_button("Delete", Gtk.ResponseType.ACCEPT)
        remove.get_style_context().add_class("danger")
        dialog.set_default_response(Gtk.ResponseType.CANCEL)

        def destroy(*_):
            if self.confirmation is dialog:
                self.confirmation = None

        def response(_, result):
            dialog.destroy()
            if not self.closed and result == Gtk.ResponseType.ACCEPT:
                callback()

        dialog.connect("destroy", destroy)
        dialog.connect("response", response)
        dialog.show_all()
        dialog.present()

    def _voice_refresh(self, message=""):
        if self.closed:
            return
        for child in self.voice_page.get_children():
            child.destroy()
        voice = column(12)
        voice.get_style_context().add_class("card")
        self.voice_page.pack_start(voice, False, False, 0)
        try:
            enrolled = self.speaker._load() is not None
        except (OSError, ValueError, RuntimeError):
            voice.pack_start(label("Voice profile unavailable", "error"), False, False, 0)
            voice.pack_start(label("Your saved voice profile could not be read safely.", "muted"), False, False, 0)
        else:
            if not enrolled:
                self._voice_access_card(voice)
            voice.pack_start(
                label("Your voice is enrolled" if enrolled else "No voice profile yet", "section-title"),
                False,
                False,
                0,
            )
            voice.pack_start(
                label(
                    "Freefall keeps only your voiceprint on this computer. No audio is saved."
                    if enrolled
                    else "Optional enrollment uses three short readings and saves only your local voiceprint. It turns off open voice access to memory. No audio is saved."
                ),
                False,
                False,
                0,
            )
            voice.pack_start(
                label(
                    "Guests can ask basic questions such as the time or simple arithmetic. Your enrolled voice or the keyboard can access private memories. Voiceprints are a convenience, not authentication."
                    if enrolled
                    else "Voice enrollment can distinguish your voice from guest voices for everyday use.",
                    "muted",
                ),
                False,
                False,
                0,
            )
            if enrolled:

                def remove_profile():
                    self._voice_refresh("" if self.speaker.forget() else "Unable to remove the voice profile.")

                removal = button(
                    "Remove voice profile",
                    lambda: self._confirm(
                        "Remove your voice profile?",
                        "Other voices can run regular commands again. Access to private memories will require the keyboard.",
                        remove_profile,
                    ),
                    "danger",
                )
                removal.set_halign(Gtk.Align.START)
                voice.pack_start(removal, False, False, 0)
            else:
                enroll = button("Enroll my voice", self._enroll, "primary")
                enroll.set_sensitive(self._can_enroll())
                enroll.set_halign(Gtk.Align.START)
                voice.pack_start(enroll, False, False, 0)
                if not self._can_enroll():
                    voice.pack_start(
                        label("Resume the microphone before enrolling your voice.", "muted"), False, False, 0
                    )
        if message:
            self.voice_page.pack_start(label(message, "error"), False, False, 0)
        self.voice_page.show_all()

    def _voice_access_card(self, parent):
        settings = Gtk.Box(spacing=12)
        text = column(3)
        heading = "Voice access to memory"
        text.pack_start(label(heading, "section-title"), False, False, 0)
        text.pack_start(
            label(
                "When enabled, anyone near this unlocked device can recall or change saved memories and search chat history. Voice enrollment is optional.",
                "muted",
            ),
            False,
            False,
            0,
        )
        settings.pack_start(text, True, True, 0)
        switch = Gtk.Switch()
        switch.get_accessible().set_name(heading)
        switch.set_valign(Gtk.Align.CENTER)
        settings.pack_end(switch, False, False, 0)
        parent.pack_start(settings, False, False, 0)
        status = label("", "error")
        status.set_no_show_all(True)
        status.hide()
        parent.pack_start(status, False, False, 0)

        def show_status(message):
            status.set_text(message)
            status.set_visible(bool(message))

        reverting = False

        def set_access(widget, active):
            nonlocal reverting
            if reverting:
                return True
            try:
                ok = self.speaker.set_spoken_memory(bool(active))
            except (OSError, ValueError, RuntimeError):
                ok = False
            show_status("" if ok else "Unable to change voice access.")
            if not ok:
                reverting = True
                try:
                    widget.set_active(widget.get_state())
                finally:
                    reverting = False
            return not ok

        try:
            switch.set_active(self.speaker.spoken_memory_enabled())
        except (OSError, ValueError, RuntimeError):
            switch.set_sensitive(False)
            show_status("Voice access setting unavailable.")
        switch.connect("state-set", set_access)

    def _assistant_page(self):
        page = column(12)
        page.set_border_width(12)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.add(page)
        settings = preferences.load()

        def card():
            panel = column(10)
            panel.get_style_context().add_class("card")
            page.pack_start(panel, False, False, 0)
            return panel

        behavior = card()

        def field(title, description, control):
            row = Gtk.Box(spacing=12)
            text = column(3)
            text.pack_start(label(title), False, False, 0)
            text.pack_start(label(description, "muted"), False, False, 0)
            row.pack_start(text, True, True, 0)
            control.get_accessible().set_name(title)
            control.set_valign(Gtk.Align.CENTER)
            row.pack_end(control, False, False, 0)
            behavior.pack_start(row, False, False, 0)

        def choice(key, options):
            control = Gtk.ComboBoxText()
            for value, text in options:
                control.append(value, text)
            control.set_active_id(settings[key])
            return control

        speed = choice("response_speed", (("quick", "Quick"), ("balanced", "Balanced"), ("careful", "Detailed")))
        field("Local answers", "Quick answers are shorter. Detailed answers have room for more explanation.", speed)
        continuous = Gtk.CheckButton()
        continuous.set_active(settings["continuous_followup"])
        field(
            "Keep listening until I say “bye” or “rest”",
            "After a wake phrase, Freefall can pick up nearby speech while the waveform is visible.",
            continuous,
        )
        followup = Gtk.SpinButton.new_with_range(preferences.MIN_FOLLOWUP_SECONDS, preferences.MAX_FOLLOWUP_SECONDS, 1)
        followup.set_numeric(True)
        followup.set_value(settings["followup_seconds"])
        followup.set_sensitive(not continuous.get_active())
        continuous.connect("toggled", lambda control: followup.set_sensitive(not control.get_active()))
        field("Timed follow-ups", "Seconds to listen between requests when continuous listening is off.", followup)

        try:
            from gestures import available

            can_gesture = bool(available())
        except (ImportError, OSError, ValueError, RuntimeError):
            can_gesture = False

        pointer = choice("pointer_speed", (("slow", "Slow"), ("normal", "Normal"), ("fast", "Fast")))
        pointer.set_sensitive(can_gesture)
        field("Pointer speed", "Speed of supported desktop gestures.", pointer)

        desktop_gestures = Gtk.Switch()
        desktop_gestures.set_active(settings["reviewed_gestures"])
        desktop_gestures.set_sensitive(can_gesture)
        field(
            "Reviewed desktop gestures",
            "Review proposed clicks, pointer movement, scrolling, drags and keystrokes before Freefall acts."
            if can_gesture
            else "Pointer and keyboard gestures are unavailable in this desktop session.",
            desktop_gestures,
        )
        countdown = Gtk.CheckButton()
        countdown.set_active(settings["action_countdown"])
        countdown.set_sensitive(can_gesture and desktop_gestures.get_active())
        desktop_gestures.connect(
            "notify::active", lambda control, _property: countdown.set_sensitive(can_gesture and control.get_active())
        )
        field(
            "Run supported actions after a 5-second countdown",
            "Covers navigation keys, scrolling, pointer moves and closing the foreground browser tab or window. "
            "Nearby speech can start the countdown. Choose Cancel or Stop within five seconds.",
            countdown,
        )
        if can_gesture and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            behavior.pack_start(
                label(
                    "Your first desktop-control request may ask you to confirm Super+Shift+F11. "
                    "It is also your emergency stop shortcut.",
                    "muted",
                ),
                False,
                False,
                0,
            )

        instructions_panel = card()
        instructions_panel.pack_start(label("Custom instructions", "section-title"), False, False, 0)
        instructions_panel.pack_start(
            label("Set the style of local answers. These instructions are saved on this computer.", "muted"),
            False,
            False,
            0,
        )
        instructions = Gtk.Entry()
        instructions.get_accessible().set_name("Custom instructions")
        instructions.set_max_length(preferences.MAX_INSTRUCTIONS)
        instructions.set_text(settings["instructions"])
        instructions.set_placeholder_text("For example, use short paragraphs and metric units")
        instructions_panel.pack_start(instructions, False, False, 0)

        shortcut_panel = card()
        shortcut_panel.pack_start(label("Talk shortcut", "section-title"), False, False, 0)
        hyprland = bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))
        shortcut_panel.pack_start(
            label(
                "Use the example for your Hyprland configuration format. Choose unused keys."
                if hyprland
                else "Assign this command to an unused shortcut in your desktop’s keyboard settings.",
                "muted",
            ),
            False,
            False,
            0,
        )

        def shortcut_example(title, line):
            example = Gtk.Entry()
            example.get_accessible().set_name(title)
            example.set_text(line)
            example.set_editable(False)
            shortcut_panel.pack_start(label(title), False, False, 0)
            shortcut_panel.pack_start(example, False, False, 0)

        if hyprland:
            shortcut_example(
                "Lua",
                'hl.bind("SUPER + SHIFT + SPACE", hl.dsp.exec_cmd("~/.local/bin/freefall talk"))',
            )
            shortcut_example("Hyprlang", "bind = SUPER SHIFT, SPACE, exec, ~/.local/bin/freefall talk")
        else:
            shortcut_example("Shortcut command", shlex.quote(str(Path.home() / ".local/bin/freefall")) + " talk")
        shortcut_panel.pack_start(
            label("This starts Freefall if it is stopped. Unmute the microphone before speaking.", "muted"),
            False,
            False,
            0,
        )

        footer = Gtk.Box(spacing=8)
        status = label("")
        footer.pack_start(status, True, True, 0)

        def save():
            followup.update()
            try:
                preferences.save(
                    {
                        "response_speed": speed.get_active_id(),
                        "pointer_speed": pointer.get_active_id() if can_gesture else settings["pointer_speed"],
                        "followup_seconds": followup.get_value_as_int(),
                        "continuous_followup": continuous.get_active(),
                        "action_countdown": countdown.get_active(),
                        "reviewed_gestures": (
                            desktop_gestures.get_active() if can_gesture else settings["reviewed_gestures"]
                        ),
                        "instructions": instructions.get_text(),
                    }
                )
            except (OSError, ValueError):
                status.get_style_context().add_class("error")
                status.set_text("Could not save these settings.")
            else:
                status.get_style_context().remove_class("error")
                status.set_text("Saved")

        footer.pack_end(button("Save settings", save, "primary"), False, False, 0)
        page.pack_start(footer, False, False, 0)
        return scroll

    def _review_page(self, store, title, fields):
        page = column(12)
        page.set_border_width(12)
        settings = Gtk.Box(spacing=12)
        text = column(3)
        heading = "Save preferences automatically" if fields == ("fact",) else "Save chat history"
        text.pack_start(label(heading, "section-title"), False, False, 0)
        text.pack_start(label("Stored locally. Review or remove saved items below.", "muted"), False, False, 0)
        settings.pack_start(text, True, True, 0)
        switch = Gtk.Switch()
        switch.get_accessible().set_name(heading)
        switch.set_valign(Gtk.Align.CENTER)
        settings.pack_end(switch, False, False, 0)
        page.pack_start(settings, False, False, 0)
        status = label("", "error")
        status.set_no_show_all(True)
        status.hide()
        page.pack_start(status, False, False, 0)

        def show_status(message):
            status.set_text(message)
            status.set_visible(bool(message))

        row = Gtk.Box(spacing=8)
        search = Gtk.SearchEntry()
        search.set_placeholder_text("Search " + title.lower())
        search.get_accessible().set_name("Search " + title.lower())
        row.pack_start(search, True, True, 0)
        page.pack_start(row, False, False, 0)
        items = column(9)
        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_min_content_height(200)
        scroll.add(items)
        page.pack_start(scroll, True, True, 0)

        def refresh():
            for child in items.get_children():
                child.destroy()
            try:
                rows = store.list_items()
                visible = matching_items(rows, search.get_text(), fields)
            except (OSError, TypeError, KeyError, ValueError, RuntimeError):
                clear.set_sensitive(False)
                items.pack_start(label("Unable to read saved items safely.", "error"), False, False, 0)
            else:
                clear.set_sensitive(bool(rows))
                if not visible:
                    empty = "No saved " + title.lower() + " yet." if not rows else "No matching items."
                    items.pack_start(label(empty, "muted"), False, False, 0)
                for item in visible:
                    card = column(8)
                    card.get_style_context().add_class("card")
                    for field in fields:
                        card.pack_start(label(item[field], "muted" if field == "answer" else ""), False, False, 0)
                    idx = item["id"]
                    remove = button(
                        "Delete",
                        lambda item_id=idx: self._confirm(
                            "Delete this saved item?",
                            "This item will be removed from your local data.",
                            lambda: mutate(lambda: store.forget_item(item_id)),
                        ),
                        "danger",
                    )
                    remove.set_halign(Gtk.Align.END)
                    card.pack_start(remove, False, False, 0)
                    items.pack_start(card, False, False, 0)
            items.show_all()

        def mutate(operation):
            try:
                ok = operation()
            except (OSError, TypeError, KeyError, ValueError, RuntimeError):
                ok = False
            show_status("" if ok else "Unable to save changes. Please try again.")
            refresh()

        reverting = False

        def set_automatic(widget, active):
            nonlocal reverting
            if reverting:
                return True
            try:
                ok = store.set_automatic(bool(active))
            except (OSError, ValueError, RuntimeError):
                ok = False
            show_status("" if ok else "Unable to change the saving setting.")
            if not ok:
                reverting = True
                try:
                    widget.set_active(widget.get_state())
                finally:
                    reverting = False
            # The default handler commits the visual state on success.
            return not ok

        try:
            switch.set_active(store.automatic_enabled())
        except (OSError, ValueError, RuntimeError):
            switch.set_sensitive(False)
            show_status("Saving setting unavailable.")
        switch.connect("state-set", set_automatic)
        clear = button(
            "Clear all",
            lambda: self._confirm(
                "Clear all " + title.lower() + "?",
                "This removes all saved items on this page.",
                lambda: mutate(store.clear_items),
            ),
            "danger",
        )
        row.pack_end(clear, False, False, 0)
        search.connect("search-changed", lambda *_: refresh())
        refresh()
        return page


def show_preferences():
    """Open the Assistant settings without initializing voice or memory."""
    panel = MemoryPanel(Gtk.main_quit, assistant_only=True)
    panel.present()
    Gtk.main()
