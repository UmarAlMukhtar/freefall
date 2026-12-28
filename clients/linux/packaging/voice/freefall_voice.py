#!/usr/bin/env python3
"""Hands-free Freefall coordinator. Audio and requests stay in child-process pipes."""

from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path
from dataclasses import replace
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable


VOICE_DIR = Path(__file__).resolve().parent
# Isolated Python does not add the script directory to sys.path.
sys.path.insert(0, str(VOICE_DIR))
try:
    import command_learning
    import draft_request
    import grounded
    from conversation import clean_turn
    from session_tasks import (
        Request,
        SessionTasks,
        cancelled_launch_report,
        contains_dictation_request,
        dictation_leadin,
        interruption_control,
        launch_interruption,
        pending_stop_hold,
        private_preview,
        private_request,
        provisional_draft,
        redirect_text,
    )

    try:
        import preferences
    except ModuleNotFoundError as missing:
        if missing.name != "preferences":
            raise
        preferences = None
finally:
    sys.path.pop(0)

MAX_REQUEST = 2000
MAX_RESULT = 12000
RESULT_DURATION_MS = 10000
FOLLOWUP_SECONDS = 15
FOLLOWUP_ACK_SECONDS = 3
FOLLOWUP_EXPIRY_GRACE_SECONDS = 3
FOLLOWUP_PREFERENCE_POLL_SECONDS = 2
TALK_DEVICE_WAIT_SECONDS = 8
TALK_SIGNAL = signal.SIGRTMIN + 5
ACTION_TIMEOUT_SECONDS = 150
INPUT_APPROVAL_TIMEOUT_SECONDS = 1.25
MAX_INPUT_TICKET = 2**31 - 1
MAX_INPUT_DEPTH = 8
CALIBRATION_TIMEOUT_SECONDS = 180
HEARTBEAT_TIMEOUT_SECONDS = 40
DEVICE_POLL_SECONDS = 3
STOP_MONITOR_RETRY_SECONDS = 5
STOP_ID_ENV = "FREEFALL_VOICE_STOP_ID"
APP_QUESTION = "Which application should I open?"
DICTATION_FAILURES = {
    "focus": "Focus an editable text field and try again.",
    "unsupported": "This field doesn't support dictation.",
    "protected": "Freefall skips protected fields.",
    "changed": "The focused field or text cursor changed. Check the field before trying again.",
    "unverified": "I couldn't verify the full insertion. Check the field before trying again.",
    "rejected": "The field didn't accept the text.",
    "cancelled": "The request was cancelled.",
    "too_long": "Try dictating a shorter passage.",
    "mixed": "Say what you want to type in a separate request.",
}
DRAFT_PROGRESS = {
    "Confirm your stop shortcut": "Press your configured Freefall stop shortcut once now.",
    "Stop shortcut ready": "Press it again at any time to stop.",
    "Preparing your view": "Using the monitor approved in Freefall settings.",
    "Opening Glyph": "",
    "Searching for the app in Glyph": "",
    "Selecting the visible result": "",
    "Checking for an empty draft field": "",
}
LOCK_NAMES = {"hyprlock", "swaylock", "gtklock", "i3lock", "waylock", "betterlockscreen", "xsecurelock"}


def command_prefix(text: str) -> str:
    return re.sub(
        r"^(?:(?:please|(?:can|could|would|will)\s+you|i want you to|actually|okay|ok|alright|all right|now|well|so|just|hey)[\s,:;.!?…—–-]+)+",
        "",
        text.strip(),
        flags=re.I,
    )


def valid_player(value) -> str | None:
    if (
        isinstance(value, str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}", value)
        and value.casefold().removeprefix("org.mpris.mediaplayer2.").split(".")[0]
        not in {"playerctld", "playerctl", "mpris-proxy", "proxy", "mpris_proxy"}
    ):
        return value
    return None


def control_command(text: str) -> str | None:
    """Recognize exact control phrases without interpreting dictation as controls."""
    if launch_interruption(text):
        return "stop"
    command = command_prefix(text.lower())
    command = re.sub(r"^(?:hey[\s,]+)?free[\s-]*fall[\s,.:;!?–—-]+", "", command)
    command = command_prefix(command)
    if command.startswith(('"', "'", "“", "‘", "`")) or is_dictation(command):
        return None
    if interruption := interruption_control(command):
        return interruption
    normalized = re.sub(r"[^a-z0-9 ]", "", command)
    normalized = " ".join(normalized.split())
    normalized = re.sub(r"^(?:hey )?free ?fall ", "", normalized)
    normalized = command_prefix(normalized).removesuffix(" please")
    if normalized in {"stop", "cancel", "never mind", "nevermind", "stop that", "cancel request", "stop request"}:
        return "stop"
    if normalized in {"pause tasks", "pause work", "pause session", "pause the session"}:
        return "pause_tasks"
    if normalized in {"resume tasks", "resume work", "resume session", "resume the session"}:
        return "resume_tasks"
    if normalized in {"skip this request", "skip task", "skip this task"}:
        return "skip"
    if normalized in {"clear queue", "clear the queue"}:
        return "clear_queue"
    if normalized in {"end session", "end the session"}:
        return "end"
    if normalized in {
        "stop listening",
        "pause listening",
        "mute microphone",
        "pause microphone",
        "pause mic",
        "mute mic",
    }:
        return "pause"
    if normalized in {
        "go to sleep",
        "thats all",
        "that is all",
        "goodbye",
        "good bye",
        "no thanks",
        "bye",
        "bye bye",
        "rest",
        "take a rest",
    }:
        return "sleep"
    if normalized in {"enroll my voice", "recognize my voice"}:
        return "enroll"
    if normalized in {
        "do you recognize my voice",
        "do you recognise my voice",
        "do you recognize me",
        "do you recognise me",
        "does my voice match",
    }:
        return "speaker_status"
    if normalized in {"settings", "open freefall settings", "freefall settings"}:
        return "settings"
    if normalized in {
        "learn my voice",
        "learn my accent",
        "learn how i speak",
        "calibrate my voice",
        "calibrate my accent",
        "calibrate my speech",
    }:
        return "calibrate"
    if normalized in {"help", "what can you do", "show me how to use freefall", "how do i use freefall"}:
        return "help"
    return None


class SessionLockCheck:
    """Read logind directly and periodically check compositor lock-client processes."""

    def __init__(self):
        self.system_bus = None
        self.session_bus = None
        self.session_path = None
        self.next_bus_retry = 0.0
        self.next_session_refresh = 0.0
        self.next_process_check = 0.0
        self.process_locked = False
        self.next_screensaver_check = 0.0
        self.screensaver_present = False
        self.guard = threading.Lock()

    def _call(self, bus, name, path, interface, method, args=None):
        return bus.call_sync(
            name,
            path,
            interface,
            method,
            args,
            None,
            self.Gio.DBusCallFlags.NONE,
            300,
            None,
        )

    def _get(self, bus, name, path, interface, property_name):
        answer = self._call(
            bus,
            name,
            path,
            "org.freedesktop.DBus.Properties",
            "Get",
            self.GLib.Variant("(ss)", (interface, property_name)),
        )
        return answer.get_child_value(0).get_variant().unpack()

    def _connect(self, now):
        if now < self.next_bus_retry:
            return
        self.next_bus_retry = now + 15
        try:
            from gi.repository import Gio, GLib
        except ImportError:
            return
        self.Gio, self.GLib = Gio, GLib
        if self.system_bus is None:
            try:
                self.system_bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
            except GLib.Error:
                pass
        if self.session_bus is None:
            try:
                self.session_bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            except GLib.Error:
                pass

    def _logind_locked(self, now):
        if self.system_bus is None:
            return False
        name = "org.freedesktop.login1"
        manager = "/org/freedesktop/login1"
        interface = name + ".Manager"
        try:
            if now >= self.next_session_refresh:
                self.next_session_refresh = now + 15
                session = os.environ.get("XDG_SESSION_ID", "")
                if session:
                    args = self.GLib.Variant("(s)", (session,))
                    self.session_path = self._call(
                        self.system_bus, name, manager, interface, "GetSession", args
                    ).unpack()[0]
                else:
                    args = self.GLib.Variant("(u)", (os.getuid(),))
                    user_path = self._call(self.system_bus, name, manager, interface, "GetUser", args).unpack()[0]
                    _, self.session_path = self._get(self.system_bus, name, user_path, name + ".User", "Display")
            return bool(
                self.session_path
                and self.session_path != "/"
                and self._get(self.system_bus, name, self.session_path, name + ".Session", "LockedHint")
            )
        except self.GLib.Error:
            self.session_path = None
            return False

    def _screensaver_locked(self, now):
        if self.session_bus is None:
            return False
        name = "org.freedesktop.ScreenSaver"
        try:
            if now >= self.next_screensaver_check:
                self.next_screensaver_check = now + 10
                args = self.GLib.Variant("(s)", (name,))
                self.screensaver_present = self._call(
                    self.session_bus,
                    "org.freedesktop.DBus",
                    "/org/freedesktop/DBus",
                    "org.freedesktop.DBus",
                    "NameHasOwner",
                    args,
                ).unpack()[0]
            if self.screensaver_present:
                return bool(
                    self._call(self.session_bus, name, "/org/freedesktop/ScreenSaver", name, "GetActive").unpack()[0]
                )
        except self.GLib.Error:
            self.screensaver_present = False
        return False

    @staticmethod
    def _lock_client_running():
        uid = os.getuid()
        try:
            for path in Path("/proc").iterdir():
                if not path.name.isdigit():
                    continue
                try:
                    if path.stat().st_uid != uid:
                        continue
                    name = (path / "comm").read_text().strip()
                    if name in LOCK_NAMES:
                        return True
                    if name == "qs" or name.startswith("quickshell"):
                        args = (path / "cmdline").read_bytes().split(b"\0")[1:]
                        if any(
                            option in (b"-p", b"--path") and value.endswith(b"/glyph/lock.qml")
                            for option, value in zip(args, args[1:])
                        ):
                            return True
                except (OSError, UnicodeError):
                    continue
        except OSError:
            pass
        return False

    def __call__(self, *, immediate=False):
        # Poll lock-client processes every two seconds as a fallback, and check
        # afresh before dispatching a request or resuming an open microphone.
        with self.guard:
            now = time.monotonic()
            self._connect(now)
            if immediate or now >= self.next_process_check:
                self.next_process_check = now + 2
                self.process_locked = self._lock_client_running()
            return self.process_locked or self._logind_locked(now) or self._screensaver_locked(now)


def is_dictation(text: str) -> bool:
    # Match the dispatcher's supported polite and dictation prefixes so that
    # literal dictated content is never rendered in the overlay.
    return dictation_leadin(text) is not None


def normalize_typed_command(text: str) -> str:
    """Remove pasted command wrappers while keeping the command's original content."""
    quote_pairs = {'"': '"', "'": "'", "“": "”", "‘": "’"}
    wake_pattern = re.compile(r"^(?:hey[\s,]+)?free[\s-]*fall(?=$|[\s,.:;!?–—-])", re.I)
    separators = " \t\r\n,.:;!?–—-"
    text = text.strip()
    while text and not is_dictation(text):
        # A copied example can have punctuation outside its enclosing quotes.
        # Strip one matching pair at a time, leaving internal quotation intact.
        enclosed = text.rstrip(separators)
        closing = quote_pairs.get(text[0])
        if closing and len(enclosed) >= 2 and enclosed.endswith(closing):
            text = enclosed[1:-1].strip()
            continue
        wake = wake_pattern.match(text)
        if wake:
            text = text[wake.end() :].lstrip(separators)
            continue
        break
    if not text.strip(separators + "".join(quote_pairs) + "".join(quote_pairs.values())):
        return ""
    return text


def spoken_memory_enabled():
    """Read the explicit local opt-in; unverifiable state never grants access."""
    sys.path.insert(0, str(VOICE_DIR))
    try:
        from speaker import spoken_memory_enabled as opted_in

        return opted_in() is True
    except (ImportError, OSError, ValueError):
        return False
    finally:
        sys.path.pop(0)


def channel_followup(text):
    """Interpret one possible short reply using the YouTube handler's grammar."""
    sys.path.insert(0, str(VOICE_DIR))
    try:
        from youtube import channel_reply

        return channel_reply(text)
    except (ImportError, OSError, ValueError):
        return None
    finally:
        sys.path.pop(0)


def app_followup(text):
    """Recognize a standalone installed app name without launching or guessing."""
    if re.match(
        r"^(?:open|launch|start|show|play|search|find|press|click|draw|tell|what|how|where|why)\b",
        command_prefix(text),
        re.I,
    ):
        return None
    sys.path.insert(0, str(VOICE_DIR))
    try:
        from local_actions import known_app, launch_target

        if launch_target(text) is not None:
            return None
        name = launch_target("open " + text)
        if name is not None and known_app(name):
            return "open " + name
    except (ImportError, OSError, ValueError):
        pass
    finally:
        sys.path.pop(0)
    return None


def is_standalone_launch(text):
    """Recognize explicit launch grammar without resolving or opening the app."""
    sys.path.insert(0, str(VOICE_DIR))
    try:
        from local_actions import launch_target

        return launch_target(text) is not None
    except (ImportError, ValueError):
        return False
    finally:
        sys.path.pop(0)


def read_child(process, kind: str, deliver: Callable):
    """Forward bounded, structured events; never log raw child output."""
    try:
        while line := process.stdout.readline(65536):
            if len(line) >= 65536 and not line.endswith("\n"):
                while line and not line.endswith("\n"):
                    line = process.stdout.readline(65536)
                continue
            try:
                event = json.loads(line)
            except (ValueError, TypeError):
                continue
            if isinstance(event, dict) and isinstance(event.get("event"), str):
                deliver(kind, process, event)
    except (OSError, UnicodeError, ValueError):
        pass
    finally:
        process.stdout.close()
        stream = getattr(process, "stdin", None)
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        process.wait()
        deliver(kind, process, {"event": "exit"})


def terminate(process, *, blocking: bool = False):
    """Terminate the private helper group. Opened applications use their own group."""
    if process is None or process.poll() is not None:
        return
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return

    def finish():
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=0.5)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                pass

    if blocking:
        finish()
    else:
        threading.Thread(target=finish, daemon=True).start()


def default_microphone():
    """Inspect PulseAudio metadata only; never read or record microphone audio."""
    try:

        def metadata(*args):
            result = subprocess.run(
                ["pactl", "--format=json", *args],
                capture_output=True,
                check=True,
                timeout=2,
                text=True,
            )
            return json.loads(result.stdout)

        default = metadata("info").get("default_source_name")
        sources = metadata("list", "sources")
        for source in sources:
            if source.get("name") != default:
                continue
            if (
                not default
                or default.endswith(".monitor")
                or source.get("monitor_of_sink") not in (None, -1, 4294967295, "4294967295", "n/a")
            ):
                return (default, False, False)
            return (default, bool(source.get("mute")), True)
        return (default, False, False)
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError):
        # Unknown metadata health must not prevent trying the normal recorder.
        return None


def voice_screen_requested():
    """Check the opt-in marker for launching the idle helper only."""
    if not (
        os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        and os.environ.get("WAYLAND_DISPLAY")
        and os.environ.get("FREEFALL_NO_RESTORE_TOKEN", "").strip().lower() not in {"true", "1"}
    ):
        return False
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    return (state / "freefall/voice-screen-enabled").is_file()


class Coordinator:
    """Main-thread state machine with injectable GTK, process and lock interfaces."""

    def __init__(self, glib, overlay_factory, root: Path, *, lock_check=None, popen=subprocess.Popen, status_path=None):
        self.glib = glib
        self.overlay = overlay_factory(self.stop, self.toggle_pause, self.settings, self.submit)
        self.root = root
        self.lock_check = lock_check or SessionLockCheck()
        self.popen = popen
        self.listener = None
        self.pending_wake = None
        self.action = None
        self.standby = None
        self.standby_env = None
        self.standby_retry = 0.0
        self.preview_token = None
        self.stop_monitor = None
        self.stop_monitor_id = None
        self.stop_monitor_retry_at = 0.0
        self.paused = os.environ.get("FREEFALL_START_PAUSED") == "1"
        self.locked = False
        self.closed = False
        self.listener_ready = False
        self.signal_lost = False
        self.intent_active = False
        self.preview_private = False
        self.preview_draft = False
        self.intent_token = None
        self.intent_followup_confirmed = False
        self.intent_started_during_action = False
        self.interrupted_by_voice = None
        self.action_complete = False
        self.action_interrupted = False
        self.action_input_depth = 0
        self.action_gate = False
        self.input_tickets = []
        self.last_input_ticket = 0
        self.capture_hidden = False
        self.action_hidden = False
        self.action_started = 0.0
        self.listener_started = 0.0
        self.last_status = ("working", "", "")
        self.heard_command = ""
        self.dictating = False
        self.state = "ready"
        self.signal_warning_visible = False
        self.retry_delay = 1
        self.retry_at = 0.0
        self.result_timer = None
        self.lock_pending = False
        self.device_pending = False
        self.next_device_poll = 0.0
        self.microphone = None
        self.last_heartbeat = None
        self.heartbeat_at = 0.0
        self.last_published = None
        self.status_path = status_path
        self.followup_token = None
        self.followup_deadline = None
        self.followup_open = False
        self.followup_preference_poll_at = 0.0
        self.followup_ack_at = None
        self.followup_confirmed = False
        self.typed_followup = None
        self.next_token = 0
        self.talk_until = 0.0
        self.action_can_follow = False
        self.tasks_explicitly_held = False
        self.session_player = None
        self.session_screen_context = False
        self.session_correction_key = None
        self.session_previous_command = ""
        self.session_conversation = None
        self.session_speaker = None
        self.session_personal = False
        self.session_channel = False
        self.session_app = False
        self.session_point = None
        self.action_previous_command = ""
        self.action_question = ""
        self.action_player = None
        self.action_speaker = None
        self.action_personal = False
        self.action_channel_reply = False
        self.action_app_reply = False
        self.action_local = False
        self.calibrating = False
        self.request_metadata = {}
        self.memory_panel = None
        self.memory_ticket = None
        self.tasks = SessionTasks()
        self.ink = None
        self.ink_hidden = False
        self.overlay.on_memory = self.open_memory_panel
        self.overlay.on_typing = self.typing_started
        self.overlay.on_typing_cancel = self.cancel_typed_followup
        self.overlay.on_minimize = self.cancel_followup
        self.overlay.on_session = self.session_control

    def publish_tasks(self):
        update = getattr(self.overlay, "tasks", None)
        if update is not None:
            update(*self.tasks.view())

    def finish_task(self, outcome):
        self.tasks.finish(outcome)
        self.publish_tasks()

    def clear_ink(self):
        self.session_point = None
        if self.ink is not None:
            self.ink.clear()
        self.release_ink()

    def release_ink(self):
        if self.ink_hidden:
            self.ink_hidden = False
            if self.locked or self.closed:
                self.ink.clear()
            self.ink.restore()

    def apply_ink(self, instruction):
        if (
            self.action is None
            or self.action_complete
            or self.action_interrupted
            or self.tasks.active is None
            or self.calibrating
            or self.dictating
        ):
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        try:
            if self.ink is None:
                sys.path.insert(0, str(VOICE_DIR))
                try:
                    from ink import Layer
                finally:
                    sys.path.pop(0)
                self.ink = Layer()
            text = self.ink.apply(instruction)
        except Exception:
            self.action_event({"event": "error", "text": "Couldn't show that annotation."})
        else:
            point_ref = None
            if (
                text == "Highlighted the matching control."
                and self.action_can_follow
                and self.tasks.active is not None
                and not self.tasks.active.private
                and not self.tasks.active.typed
                and self.action_speaker in (None, "owner")
                and self.point_followup_enabled()
            ):
                point_ref = grounded.remember(self.tasks.active.text, instruction)
            self.action_event({"event": "done", "text": text}, completed_point=point_ref)

    def interrupt_task(self):
        if self.action is not None and not self.action_complete and not self.action_interrupted:
            self.action_interrupted = True
            terminate(self.action)
            self.reset_input_gate()
            self.action_can_follow = False
            self.finish_task("Interrupted")

    def interrupt_input_for_voice(self):
        if self.tasks.active is not None:
            self.interrupted_by_voice = self.tasks.active
        self.interrupt_task()
        if self.tasks.queued:
            self.tasks.paused = True
            self.publish_tasks()
        self.clear_ink()

    def abandon_voice_interruption(self):
        if self.interrupted_by_voice is not None:
            self.interrupted_by_voice = None
            if self.tasks.queued:
                self.tasks.paused = True
                self.publish_tasks()

    def session_control(self, command):
        if self.closed or self.locked or self.memory_ticket is not None:
            return
        if command == "stop":
            self.stop()
            return
        if command == "end":
            self.end_session()
            return
        if command == "pause":
            self.tasks_explicitly_held = True
            self.tasks.paused = True
            self.discard_standby()
            self.cancel_followup()
            self.interrupt_task()
            self.clear_ink()
            self.result("paused", "Session paused", "Resume to continue queued requests.")
        elif command == "resume":
            if not self.tasks.paused:
                return
            self.tasks_explicitly_held = False
            self.tasks.paused = False
            if not self.drain_tasks():
                self.idle()
        elif command == "clear_queue":
            self.tasks.queued.clear()
        elif command == "skip":
            if self.action is not None and not self.action_complete:
                self.interrupt_task()
                self.result("done", "Skipped the active request.")
        self.publish_tasks()

    def end_session(self):
        self.tasks.queued.clear()
        self.tasks_explicitly_held = False
        self.interrupt_task()
        self.tasks.reset()
        self.clear_ink()
        self.pause()
        self.clear_request()
        self.publish_tasks()
        self.show("paused", "Session ended", "Unmute or type to start again.")

    def talk(self):
        """Open a listening window from an explicit user shortcut."""
        if self.closed or self.locked or self.memory_ticket is not None or self.calibrating:
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        if self.paused or (self.microphone and (self.microphone[1] or not self.microphone[2])):
            self.result("paused" if self.paused else "error", "Microphone unavailable", "Unmute or select an input.")
            return
        if self.intent_active or getattr(self.overlay, "_typing", False):
            return
        self.talk_until = time.monotonic() + TALK_DEVICE_WAIT_SECONDS
        self.check_talk()

    def check_talk(self):
        if not self.talk_until:
            return
        if time.monotonic() >= self.talk_until:
            self.talk_until = 0.0
            self.result("error", "Microphone unavailable", "Check the selected input.")
        elif self.listener_ready and not self.signal_lost:
            self.talk_until = 0.0
            self.clear_context()
            self.cancel_followup(keep_context=True)
            if self.arm_followup(timed=True):
                self.show("listening", "Ready to listen")

    def drain_tasks(self):
        if (
            not self.tasks.queued
            or self.tasks.paused
            or self.action is not None
            or self.intent_active
            or self.wake_waiting()
            or self.closed
            or self.locked
            or self.memory_ticket is not None
            or getattr(self.overlay, "_typing", False)
        ):
            return False
        request = self.tasks.queued.popleft()
        self.handle_command(
            request.text,
            typed=request.typed,
            followup=request.followup,
            speaker=request.speaker,
            queued_request=request,
        )
        self.publish_tasks()
        return True

    def listener_control(self, message):
        stream = getattr(self.listener, "stdin", None)
        if stream is None:
            return False
        try:
            stream.write(message + "\n")
            stream.flush()
            return True
        except (OSError, ValueError):
            return False

    def clear_context(self):
        self.cancel_typed_followup()
        self.session_player = None
        self.session_screen_context = False
        self.session_correction_key = None
        self.session_previous_command = ""
        self.session_conversation = None
        self.session_speaker = None
        self.session_personal = False
        self.session_channel = False
        self.session_app = False
        self.session_point = None

    def point_followup_enabled(self):
        return (
            os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
            and preferences is not None
            and preferences.load().get("reviewed_gestures") is True
            and voice_screen_requested()
        )

    def current_point(self):
        if self.session_point is None or not self.point_followup_enabled():
            return None
        deadline, point_ref = self.session_point
        if time.monotonic() >= deadline or not grounded.valid(point_ref):
            return None
        return point_ref.copy()

    def cancel_followup(self, *, keep_context=False):
        if not keep_context:
            self.action_can_follow = False
            self.action_previous_command = ""
            self.action_question = ""
            self.action_player = None
            self.action_speaker = None
            self.action_personal = False
            self.action_channel_reply = False
            self.action_app_reply = False
            self.action_local = False
            self.clear_context()
        active = self.followup_token is not None
        if active:
            self.listener_control("cancel")
            if self.followup_deadline is None:
                self.intent_active = False
        self.followup_token = None
        self.followup_deadline = None
        self.followup_open = False
        self.followup_ack_at = None
        self.followup_confirmed = False
        self.intent_followup_confirmed = False
        if active:
            self.show_followup_wave(False)
            if not self.intent_active and (not self.action or self.action_complete):
                self.idle()

    def typing_started(self):
        continuation = self.snapshot_typed_followup()
        was_listening = self.intent_active
        if self.action is not None or self.tasks.queued:
            if self.tasks.queued:
                self.tasks.paused = True
            self.interrupt_task()
            self.clear_ink()
            self.publish_tasks()
        self.clear_context()
        self.cancel_followup(keep_context=self.action is not None and not self.action_complete)
        if was_listening:
            self.intent_active = False
            self.reconnect_listener()
        self.typed_followup = continuation

    def cancel_typed_followup(self):
        self.typed_followup = None

    def typed_followup_preferences(self):
        settings = preferences.load() if preferences is not None else {}
        return settings.get("continuous_followup") is True, settings.get("followup_seconds", FOLLOWUP_SECONDS)

    def snapshot_typed_followup(self):
        deadline = self.followup_deadline
        if (
            os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local"
            or not self.followup_confirmed
            or self.followup_token is None
            or deadline is None
            or not time.monotonic() < deadline < float("inf")
            or self.intent_active
            or self.wake_waiting()
            or self.paused
            or self.locked
            or self.closed
            or not self.listener_ready
            or self.signal_lost
            or self.memory_ticket is not None
            or self.action is not None
            and not self.action_complete
            or self.action_interrupted
            or self.interrupted_by_voice is not None
            or self.tasks.paused
            or self.tasks.queued
            or self.tasks.hidden
            or self.session_speaker not in (None, "owner")
        ):
            return None
        context = {}
        if player := valid_player(self.session_player):
            context["preferred"] = player
        if self.session_screen_context is True:
            context["screen_context"] = True
        if self.action is None and (point_ref := self.current_point()):
            context["point_ref"] = point_ref
        if not context and not self.session_personal and (conversation := clean_turn(self.session_conversation)):
            context["conversation"] = conversation
        if not context:
            return None
        return deadline, self.typed_followup_preferences(), context

    def discard_work(self):
        self.tasks_explicitly_held = False
        self.tasks.queued.clear()
        self.tasks.paused = False
        self.interrupt_task()
        self.clear_ink()
        self.publish_tasks()

    def show_followup_wave(self, active):
        update = getattr(self.overlay, "followup", None)
        if update is not None:
            update(active)

    def spoken_result(self, state, text, detail="", *, eligible=False, clarification=False):
        if not clarification:
            self.result(state, text, detail)
        if not eligible or not self.can_arm_followup():
            if self.followup_open:
                self.cancel_followup(keep_context=True)
            self.clear_context()
            if clarification:
                self.result(state, text, detail)
            return
        settings = preferences.load() if preferences is not None else {}
        if self.followup_open and not self.continuous_followup(settings):
            self.cancel_followup()
            self.result(state, text, detail)
            return
        self.last_status = (state, text, detail)
        if self.followup_open and self.followup_token is not None:
            # The listener may still be confirming the token sent at launch.
            # Refresh result context independently of that acknowledgement.
            self.followup_deadline = time.monotonic() + settings.get("followup_seconds", FOLLOWUP_SECONDS)
        elif not self.arm_followup():
            self.clear_context()
            if clarification:
                self.result(state, text, detail)
            return
        if clarification:
            self.last_status = ("listening", text, "")
            self.show(*self.last_status)
        if self.result_timer is not None:
            self.glib.source_remove(self.result_timer)
            self.result_timer = None

    def can_arm_followup(self):
        if (
            self.intent_active
            or self.closed
            or self.paused
            or self.locked
            or self.memory_ticket is not None
            or self.calibrating
            or getattr(self.overlay, "_typing", False)
            or not self.listener_ready
            or self.signal_lost
            or (self.microphone and (self.microphone[1] or not self.microphone[2]))
        ):
            return False
        if self.locked_now():
            self.apply_lock(True)
            return False
        return True

    def arm_during_action(self):
        if self.followup_token is None and not self.tasks.paused and self.can_arm_followup():
            self.arm_followup(open_only=True)

    def continuous_followup(self, settings=None):
        return (
            os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
            and preferences is not None
            and (preferences.load() if settings is None else settings).get("continuous_followup") is True
        )

    def arm_followup(self, *, timed=False, open_only=False):
        settings = preferences.load() if preferences is not None else {}
        open_listening = not timed and self.continuous_followup(settings)
        if open_only and not open_listening:
            return False
        self.next_token += 1
        now = time.monotonic()
        duration = settings.get("followup_seconds", FOLLOWUP_SECONDS)
        deadline = now + duration
        message = f"arm_open {self.next_token}" if open_listening else f"arm {self.next_token} {deadline:.6f}"
        if not self.listener_control(message):
            return False
        self.followup_token = self.next_token
        self.followup_deadline = deadline
        self.followup_open = open_listening
        self.followup_preference_poll_at = now + FOLLOWUP_PREFERENCE_POLL_SECONDS
        self.followup_ack_at = now + FOLLOWUP_ACK_SECONDS
        self.followup_confirmed = False
        return True

    def publish_status(self):
        if self.status_path is None or self.closed:
            return
        if self.locked:
            lifecycle = "locked"
        elif self.paused or self.memory_ticket is not None:
            lifecycle = "paused"
        elif not self.listener_ready:
            lifecycle = "reconnecting"
        elif self.intent_active or (self.followup_open and self.followup_confirmed):
            lifecycle = "listening"
        elif self.signal_lost and not (self.microphone and self.microphone[1]):
            lifecycle = "silent"
        else:
            lifecycle = "ready"
        status = {
            "state": lifecycle,
            "muted": bool(self.microphone and self.microphone[1]),
            "heartbeat": self.last_heartbeat,
        }
        if status == self.last_published:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", dir=self.status_path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                json.dump(status, handle)
            temporary.replace(self.status_path)
            self.last_published = status
        except OSError:
            pass
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def check_device_worker(self):
        self.glib.idle_add(self.apply_device, default_microphone())

    def apply_device(self, microphone):
        self.device_pending = False
        if self.closed or microphone is None:
            return False
        previous = self.microphone
        self.microphone = microphone
        if self.paused or self.locked or self.memory_ticket is not None:
            self.publish_status()
            return False
        source_changed = previous is not None and previous[0] != microphone[0]
        if source_changed or microphone[1] or not microphone[2]:
            self.cancel_followup()
            if self.calibrating:
                self.stop_child("action", blocking=True)
                self.result("error", "Voice calibration stopped.", "Check your microphone and try again.")
        if not microphone[2]:
            if self.listener:
                self.stop_child("listener", blocking=True)
            self.listener_ready = False
            self.signal_lost = False
            self.intent_active = False
            if not self.action and microphone != previous:
                self.show("error", "No microphone available", "Select a microphone in your system sound settings.")
        elif microphone[1]:
            if source_changed:
                self.reconnect_listener()
            if not self.action and not self.intent_active:
                self.show("error", "Microphone muted", "Unmute your microphone in system sound settings.")
        elif source_changed or (previous is not None and not previous[2]):
            self.reconnect_listener()
        elif (
            previous is not None and previous[1] and self.listener_ready and not self.action and not self.intent_active
        ):
            self.idle()
        self.publish_status()
        return False

    def reconnect_listener(self):
        self.stop_child("listener", blocking=True)
        self.listener_ready = False
        self.intent_active = False
        self.retry_at = 0.0
        self.retry_delay = 1
        self.start_listener()

    def locked_now(self):
        if isinstance(self.lock_check, SessionLockCheck):
            return self.lock_check(immediate=True)
        return self.lock_check()

    def clear_request(self):
        self.heard_command = ""
        self.action_previous_command = ""
        self.action_question = ""
        self.action_player = None
        self.action_speaker = None
        self.action_personal = False
        self.action_channel_reply = False
        self.action_app_reply = False
        self.action_local = False
        self.dictating = False
        self.last_status = ("working", "", "")

    def start(self):
        if self.paused:
            self.show("paused")
        else:
            self.show("thinking", "Starting local microphone", "Say Freefall when the microphone is ready.")
        self.apply_lock(self.locked_now())
        self.glib.timeout_add(500, self.tick)
        self.refresh_stop_monitor()
        self.start_listener()

    def show(self, state: str, text: str = "", detail: str = ""):
        if self.result_timer is not None:
            self.glib.source_remove(self.result_timer)
            self.result_timer = None
        if state != "listening":
            self.preview_token = None
        self.state = state
        self.signal_warning_visible = False
        self.publish_status()
        if self.closed or self.locked or self.memory_ticket is not None:
            self.overlay.window.hide()
            return
        self.overlay.show(state, text, detail, mic_paused=self.paused)

    def result(self, state: str, text: str, detail: str = ""):
        self.show(state, text, detail)
        duration = RESULT_DURATION_MS
        if len(text) + len(detail) > 140:
            duration = min(45000, max(duration, (len(text) + len(detail)) * 45))
        self.result_timer = self.glib.timeout_add(duration, self.clear_result)

    def clear_result(self):
        self.result_timer = None
        if not (self.intent_active or self.action):
            self.idle()
        return False

    def idle(self):
        if not self.action or self.action_complete:
            self.clear_request()
        if self.locked:
            self.overlay.window.hide()
        elif self.tasks.paused:
            self.show("paused", "Session paused", "Resume to continue queued requests.")
        elif self.action_interrupted:
            self.show("working", "Stopping the prior request")
        elif self.action and not self.action_complete:
            self.show(*self.last_status)
        elif self.paused:
            self.show("paused")
        elif self.microphone and not self.microphone[2]:
            self.show("error", "No microphone available", "Select a microphone in your system sound settings.")
        elif self.microphone and self.microphone[1]:
            self.show("error", "Microphone muted", "Unmute your microphone in system sound settings.")
        elif self.listener_ready and self.signal_lost:
            self.show("error", "No microphone signal", "Check your headset or switch the input in Sound settings.")
            self.signal_warning_visible = True
        elif self.listener_ready:
            self.show("ready")
        else:
            self.show("thinking", "Connecting microphone", "Freefall will listen when ready.")

    def refresh_stop_monitor(self, *, for_action=False):
        now = time.monotonic()
        if self.stop_monitor is not None and self.stop_monitor.poll() is not None:
            self.stop_monitor = None
            self.stop_monitor_id = None
            self.stop_monitor_retry_at = now + STOP_MONITOR_RETRY_SECONDS
        # Preserve the physical Stop throughout a request, including when the
        # microphone is paused. The action's own native client handles monitor
        # loss and must never acquire a new monitor ID mid-request.
        if self.action is not None:
            return
        if (
            self.closed
            or self.locked
            or self.memory_ticket is not None
            or not voice_screen_requested()
            or (self.paused and not for_action)
        ):
            self.close_stop_monitor()
            return
        if self.stop_monitor is not None or now < self.stop_monitor_retry_at:
            return
        stop_id = secrets.token_hex(16)
        try:
            self.stop_monitor = self.popen(
                [str(self.root / "bin/freefall-linux"), "--voice-stop-monitor"],
                env=dict(os.environ, **{STOP_ID_ENV: stop_id}),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self.stop_monitor_retry_at = now + STOP_MONITOR_RETRY_SECONDS
        else:
            self.stop_monitor_id = stop_id

    def close_stop_monitor(self):
        if self.stop_monitor is not None:
            terminate(self.stop_monitor, blocking=True)
            self.stop_monitor = None
        self.stop_monitor_id = None

    def action_environment(self):
        env = dict(os.environ)
        env.pop(STOP_ID_ENV, None)
        if self.stop_monitor_id is not None:
            env[STOP_ID_ENV] = self.stop_monitor_id
        return env

    def discard_standby(self):
        process, self.standby = self.standby, None
        self.standby_env = None
        if process is not None:
            terminate(process)
            process.stdin.close()
            process.stdout.close()

    def refresh_standby(self):
        # Injected launchers simulate the ordinary one-shot protocol.
        if self.popen is not subprocess.Popen or not (self.root / "bin/freefall-linux").is_file():
            return
        if (
            self.closed
            or self.locked
            or self.paused
            or self.tasks.paused
            or self.memory_ticket is not None
            or self.calibrating
            or self.action
        ):
            self.discard_standby()
            return
        env = self.action_environment()
        if self.standby is not None:
            if self.standby.poll() is None and env == self.standby_env:
                return
            if self.standby.poll() is not None:
                self.standby_retry = max(self.standby_retry, time.monotonic() + 5)
            self.discard_standby()
        now = time.monotonic()
        if now < self.standby_retry:
            return
        self.standby_retry = now + 5
        try:
            self.standby = self.popen(
                ["/usr/bin/python3", "-I", "-u", str(VOICE_DIR / "action.py")],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self.standby_env = env
        except OSError:
            pass

    def launch(self, kind: str, argv: list[str], request: str | None = None):
        env = dict(os.environ)
        env.pop(STOP_ID_ENV, None)
        if kind == "action" and self.stop_monitor_id is not None:
            env[STOP_ID_ENV] = self.stop_monitor_id
        input_gate = (
            kind == "action"
            and request is not None
            and self.popen is subprocess.Popen
            and argv[-1] == str(VOICE_DIR / "action.py")
        )
        process = None
        if kind == "action" and request is not None and self.standby is not None:
            if self.standby.poll() is None and env == self.standby_env:
                process, self.standby = self.standby, None
                self.standby_env = None
                self.standby_retry = 0.0
            else:
                self.discard_standby()
        if process is None:
            process = self.popen(
                argv,
                env=env,
                stdin=subprocess.PIPE if request is not None or kind == "listener" else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        if request is not None:
            try:
                payload = {"text": request, **self.request_metadata}
                if input_gate:
                    payload["input_gate"] = True
                process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                if input_gate:
                    process.stdin.flush()
                else:
                    process.stdin.close()
            except (OSError, ValueError):
                with suppress(OSError, ValueError):
                    process.stdin.close()
                terminate(process)
                raise
        setattr(self, kind, process)
        if kind == "action":
            self.action_gate = input_gate
            self.reset_input_gate()
        threading.Thread(
            target=read_child,
            args=(process, kind, self.post_child_event),
            daemon=True,
        ).start()
        return process

    def post_child_event(self, kind, process, event):
        received_at = time.monotonic()
        token = event.get("token")
        if (
            kind == "listener"
            and event["event"] == "wake"
            and process is self.listener
            and not self.intent_active
            and (token is None or type(token) is int and token == self.followup_token)
            and (not self.followup_open or token is not None and self.followup_confirmed)
        ):
            # Also inhibit approval while the wake waits for its GTK turn.
            self.pending_wake = (process, received_at)
        self.glib.idle_add(self.on_event, kind, process, event, received_at)

    def wake_waiting(self):
        pending = self.pending_wake
        return pending is not None and pending[0] is self.listener

    def start_listener(self):
        if (
            self.closed
            or self.paused
            or self.locked
            or self.calibrating
            or self.memory_ticket is not None
            or self.listener
            or time.monotonic() < self.retry_at
        ):
            return
        if self.microphone is not None and not self.microphone[2]:
            if not self.action and self.state != "error":
                self.idle()
            return
        self.listener_ready = False
        self.signal_lost = False
        self.listener_started = time.monotonic()
        self.heartbeat_at = self.listener_started
        self.last_heartbeat = None
        if self.result_timer is None:
            if not self.action:
                self.show("thinking", "Connecting microphone", "Say Freefall when ready.")
            else:
                self.show(*self.last_status)
        argv = [
            str(self.root / "wake/venv/bin/python"),
            "-I",
            "-u",
            str(VOICE_DIR / "listener.py"),
            "--control-stdin",
            "--model-dir",
            str(self.root / "wake/model"),
            "--python",
            str(self.root / "venv/bin/python"),
        ]
        try:
            self.launch("listener", argv)
        except OSError:
            self.listener_failed()

    def listener_failed(self):
        self.abandon_voice_interruption()
        self.cancel_followup()
        self.listener_ready = False
        self.signal_lost = False
        self.intent_active = False
        self.retry_at = time.monotonic() + self.retry_delay
        self.retry_delay = min(30, self.retry_delay * 2)
        if not self.paused and not self.locked and not self.action:
            self.show(
                "error", "Microphone unavailable", "Freefall will reconnect automatically. Check your microphone."
            )

    def stop_child(self, kind: str, *, blocking=False):
        process = getattr(self, kind)
        if kind == "listener":
            self.abandon_voice_interruption()
            self.cancel_followup()
            self.signal_lost = False
        if kind == "action":
            self.action_interrupted = False
            self.action_gate = False
            self.action_hidden = False
            self.calibrating = False
            self.action_previous_command = ""
            self.action_question = ""
            self.action_player = None
            self.action_speaker = None
            self.action_personal = False
            self.action_channel_reply = False
            self.action_app_reply = False
            self.action_local = False
        setattr(self, kind, None)
        terminate(process, blocking=blocking)
        if kind == "action":
            self.reset_input_gate()
            self.release_ink()

    def check_lock_worker(self):
        try:
            locked = self.lock_check()
        except Exception:
            locked = False
        self.glib.idle_add(self.apply_lock, locked)

    def apply_lock(self, locked: bool):
        self.lock_pending = False
        if self.closed or locked == self.locked:
            return False
        self.locked = locked
        if locked:
            self.talk_until = 0.0
            self.close_memory_panel()
            self.discard_standby()
            # Clear drafts and private text before hiding the surface.
            close_input = getattr(self.overlay, "close_input_for_lock", None)
            if close_input is not None:
                close_input()
            self.overlay.window.hide()
            self.stop_child("action", blocking=True)
            self.clear_ink()
            self.tasks.reset()
            self.publish_tasks()
            self.close_stop_monitor()
            self.stop_child("listener")
            self.listener_ready = False
            self.intent_active = False
            self.clear_request()
            self.show("paused")
        elif self.paused:
            self.idle()
        else:
            self.retry_at = 0.0
            self.refresh_stop_monitor()
            self.start_listener()
        return False

    def check_followup(self, now):
        if self.typed_followup is not None and now >= self.typed_followup[0]:
            self.cancel_typed_followup()
        if self.followup_open and now >= self.followup_preference_poll_at:
            self.followup_preference_poll_at = now + FOLLOWUP_PREFERENCE_POLL_SECONDS
            if not self.continuous_followup():
                self.cancel_followup()
                return
        deadline = self.followup_deadline
        if deadline is None:
            return
        if not self.followup_confirmed:
            if self.followup_ack_at is not None and now >= self.followup_ack_at:
                self.cancel_followup()
            return
        if self.followup_open:
            self.expire_open_context(now)
            return
        remaining = deadline - now
        if remaining < -FOLLOWUP_EXPIRY_GRACE_SECONDS:
            # The listener normally sends expired, or wake if speech started in time.
            # Recover if its control events stopped arriving despite a live process.
            self.cancel_followup()

    def expire_open_context(self, now):
        # Keep listening after the short-lived conversation context expires.
        if now >= self.followup_deadline:
            self.followup_deadline = float("inf")
            self.clear_context()
            self.heard_command = ""
            self.last_status = ("listening", "", "")
            if not self.intent_active and (self.action is None or self.action_complete):
                self.show(*self.last_status)

    def tick(self):
        if self.closed:
            return False
        if not self.lock_pending:
            self.lock_pending = True
            threading.Thread(target=self.check_lock_worker, daemon=True).start()
        now = time.monotonic()
        self.check_talk()
        self.check_followup(now)
        if not self.device_pending and now >= self.next_device_poll:
            self.device_pending = True
            self.next_device_poll = now + DEVICE_POLL_SECONDS
            threading.Thread(target=self.check_device_worker, daemon=True).start()
        if self.listener and now - self.heartbeat_at > HEARTBEAT_TIMEOUT_SECONDS:
            self.stop_child("listener", blocking=True)
            self.listener_failed()
        timeout = CALIBRATION_TIMEOUT_SECONDS if self.calibrating else ACTION_TIMEOUT_SECONDS
        if self.action and now - self.action_started > timeout:
            self.stop_child("action", blocking=True)
            self.finish_task("Timed out")
            if self.tasks.queued:
                self.tasks.paused = True
                self.publish_tasks()
            self.action_can_follow = False
            self.clear_context()
            self.result("error", "The request timed out.", "Say Freefall to try again.")
        self.drain_tasks()
        self.refresh_stop_monitor()
        self.refresh_standby()
        self.start_listener()
        self.publish_status()
        return True

    def on_event(self, kind: str, process, event: dict, received_at=None):
        if self.closed or self.locked or process is not getattr(self, kind):
            return False
        if kind == "listener":
            try:
                self.listener_event(event)
            finally:
                if event["event"] == "wake" and self.pending_wake == (process, received_at):
                    self.pending_wake = None
        else:
            self.action_event(event, received_at=received_at)
        return False

    def listener_event(self, event: dict):
        if self.calibrating or self.memory_ticket is not None:
            return
        name = event["event"]
        token = event.get("token")
        if token is not None and (type(token) is not int or token != self.followup_token):
            return
        if name == "partial":
            if (
                not self.intent_active
                or self.state != "listening"
                or self.paused
                or self.locked
                or self.closed
                or self.signal_lost
                or token != self.preview_token
                or getattr(self.overlay, "_typing", False)
            ):
                return
            text = event.get("text", "")
            if not isinstance(text, str) or len(text) > MAX_REQUEST:
                return
            # Avoid rendering credentials, private dictation or a mixed request.
            self.preview_private = self.preview_private or private_preview(text)
            self.preview_draft = self.preview_draft or provisional_draft(text)
            if self.preview_private:
                text = ""
            update = getattr(self.overlay, "preview", None)
            if update is not None:
                update(text)
            return
        if name == "armed":
            if token is not None:
                deadline = event.get("deadline")
                if self.followup_open:
                    if event.get("continuous") is not True or "deadline" in event or self.followup_confirmed:
                        return
                    if self.followup_deadline is None:
                        if not (self.intent_active and self.intent_followup_confirmed):
                            return
                        self.clear_context()
                        self.heard_command = ""
                        self.followup_deadline = float("inf")
                        self.last_status = ("listening", "", "")
                    elif self.followup_ack_at is None or time.monotonic() >= self.followup_ack_at:
                        return
                elif "continuous" in event:
                    return
                elif (
                    type(deadline) in (int, float)
                    and time.monotonic() < deadline <= time.monotonic() + FOLLOWUP_SECONDS
                ):
                    self.followup_deadline = deadline
                elif self.session_channel or self.session_app:
                    return
                if self.followup_deadline is None:
                    return
                if self.intent_active:
                    self.intent_active = False
                    self.show(*self.last_status)
                self.followup_confirmed = True
                self.show_followup_wave(True)
                self.publish_status()
            return
        if name == "expired":
            if token is not None and self.followup_deadline is not None:
                self.cancel_followup()
            return
        if name == "exit":
            self.listener = None
            if not self.paused:
                if time.monotonic() - self.listener_started > 30:
                    self.retry_delay = 1
                self.listener_failed()
        elif name == "recording_error":
            self.stop_child("listener", blocking=True)
            self.listener_failed()
        elif name == "heartbeat":
            self.heartbeat_at = time.monotonic()
            self.last_heartbeat = time.time()
        elif name == "ready":
            self.listener_ready = True
            self.heartbeat_at = time.monotonic()
            self.retry_delay = 1
            self.retry_at = 0.0
            if not self.intent_active and not self.action and self.result_timer is None:
                self.idle()
            self.check_talk()
        elif name in {"signal_lost", "signal_restored"}:
            self.signal_lost = name == "signal_lost"
            if self.signal_lost:
                self.abandon_voice_interruption()
                self.cancel_followup()
            if (
                self.listener_ready
                and not (self.paused or self.locked or self.action or self.intent_active or self.result_timer)
                and (self.state == "ready" or self.signal_warning_visible)
                and not (self.microphone and (self.microphone[1] or not self.microphone[2]))
            ):
                self.idle()
        elif name == "wake":
            if getattr(self.overlay, "_typing", False):
                return
            if self.intent_active:
                # The listener can resume the same capture after decoding an
                # incomplete phrase. A tokened capture must have been armed.
                if (
                    self.state == "thinking"
                    and token == self.intent_token
                    and (token is None or self.intent_followup_confirmed)
                ):
                    self.show("listening", "Listening to your request", "Go ahead with your request.")
                    self.preview_token = token
                return
            if self.followup_open:
                if token is None or not self.followup_confirmed or self.followup_deadline is None:
                    return
                self.expire_open_context(time.monotonic())
            if token is None:
                self.clear_context()
                self.cancel_followup(keep_context=self.action is not None and not self.action_complete)
            confirmed_followup = (
                token is not None
                and self.followup_confirmed
                and self.followup_deadline is not None
                and time.monotonic() <= self.followup_deadline + FOLLOWUP_EXPIRY_GRACE_SECONDS
            )
            if token is not None and self.session_app and not confirmed_followup:
                self.clear_context()
            self.followup_deadline = None
            self.followup_confirmed = False
            if self.action is None:
                self.action_can_follow = False
            self.intent_active = True
            self.preview_private = False
            self.preview_draft = False
            self.intent_token = token
            self.intent_followup_confirmed = confirmed_followup
            self.intent_started_during_action = (
                self.followup_open and self.action is not None and not self.action_complete
            )
            if self.action_input_depth:
                self.interrupt_input_for_voice()
            self.show("listening", "Listening to your request", "Speak naturally. Freefall acts when you finish.")
            self.preview_token = token
            self.refresh_standby()
            self.show_followup_wave(False)
        elif name == "level" and (self.intent_active or (token is not None and self.followup_confirmed)):
            level = event.get("value")
            if isinstance(level, (int, float)):
                self.overlay.level(level)
        elif name == "thinking" and self.intent_active:
            self.show("thinking", "Understanding your request")
        elif name == "command":
            if not self.intent_active or token != self.intent_token:
                return
            open_request = self.followup_open and self.intent_followup_confirmed
            confirmed_followup = self.intent_followup_confirmed
            fresh_request = self.intent_started_during_action
            text = event.get("text", "")
            if self.preview_draft and not draft_request.matches_shape(text):
                self.listener_event({"event": "empty", "reason": "draft_unconfirmed", "token": token})
                return
            self.intent_active = False
            self.intent_token = None
            self.intent_followup_confirmed = False
            self.intent_started_during_action = False
            interrupted, self.interrupted_by_voice = self.interrupted_by_voice, None
            self.followup_token = None
            self.followup_open = False
            speaker = event.get("speaker") if "speaker" in event else None
            if "speaker" in event and speaker not in ("owner", "guest"):
                speaker = "guest"
            self.handle_command(
                text,
                followup=token is not None and not fresh_request,
                grounded_followup=confirmed_followup and not fresh_request,
                speaker=speaker,
                interrupted_request=interrupted,
            )
            if (
                open_request
                and self.action_can_follow
                and self.tasks.queued
                and not self.tasks.paused
                and speaker in (None, "owner")
                and isinstance(text, str)
                and not private_request(text)
            ):
                self.arm_during_action()
            self.drain_tasks()
        elif name == "empty":
            reason = event.get("reason")
            matching_intent = self.intent_active and token == self.intent_token
            if matching_intent and self.preview_draft and reason != "too_long":
                reason = "draft_unconfirmed"
            initial_wake = matching_intent and token is None and not self.followup_open
            resume_open = (
                matching_intent
                and token is not None
                and self.followup_open
                and self.intent_followup_confirmed
                and reason
                in {
                    "unintelligible",
                    "no_request",
                    "incomplete_request",
                    "incomplete_app_launch",
                    "draft_unconfirmed",
                    "too_long",
                }
            )
            if (self.followup_open or reason == "wake_only") and not matching_intent:
                return
            clarify_app = (
                reason == "incomplete_app_launch"
                and event.keys() <= {"event", "reason", "token"}
                and self.intent_active
                and self.state == "thinking"
                and token == self.intent_token
                and (token is None or self.intent_followup_confirmed)
                and os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
                and not (self.session_app or self.session_channel or self.session_screen_context)
                and self.interrupted_by_voice is None
                and self.action is None
                and self.tasks.active is None
                and not self.tasks.queued
                and not self.tasks.paused
            )
            self.abandon_voice_interruption()
            self.cancel_followup(keep_context=self.action is not None)
            self.intent_active = False
            self.intent_token = None
            if self.action and not self.action_complete:
                if resume_open and self.action_can_follow:
                    self.arm_during_action()
                self.idle()
            else:
                if clarify_app:
                    self.session_app = True
                    self.spoken_result("error", APP_QUESTION, "Say the app name.", eligible=True, clarification=True)
                elif reason == "wake_only" and initial_wake and self.continuous_followup():
                    self.spoken_result("listening", "", eligible=True)
                elif resume_open:
                    retry_prompt = {
                        "too_long": "Please split that into a few requests.",
                        "incomplete_request": "I only heard the start. Try saying the request again.",
                        "incomplete_app_launch": "I only heard the start. Try saying the request again.",
                        "draft_unconfirmed": "I couldn't confirm the draft. Try saying the request again.",
                    }.get(reason, "I didn't catch that. Try saying it again.")
                    self.spoken_result("listening", retry_prompt, eligible=True)
                elif reason == "wake_unconfirmed" and initial_wake and self.continuous_followup():
                    self.idle()
                elif reason == "wake_unconfirmed":
                    self.result("error", "I couldn't confirm the wake phrase", "Say “Hey Freefall” to try again.")
                elif reason == "draft_unconfirmed":
                    self.result("error", "I couldn't confirm the draft", "Try saying the request again.")
                elif reason in ("incomplete_request", "incomplete_app_launch"):
                    self.result("error", "I only heard the start of that request.", "Say “Hey Freefall” and try again.")
                elif reason == "no_request":
                    self.result("error", "I didn't hear a request", "Say Freefall and then your request.")
                elif reason == "too_long":
                    self.result("error", "Your request was too long", "Say Freefall and try a shorter request.")
                elif reason == "unintelligible":
                    self.result("error", "I couldn't understand your speech", "Say Freefall and try speaking clearly.")
                else:
                    self.result("error", "No speech recognized", "Say Freefall and try again.")
        elif name == "error":
            self.abandon_voice_interruption()
            self.cancel_followup()
            self.intent_active = False
            if self.listener_ready:
                self.result("error", "Local voice recognition is unavailable", "Say Freefall and try again.")
            else:
                self.stop_child("listener", blocking=True)
                self.listener_failed()
        self.publish_status()

    def submit(self, text):
        """Keyboard input shares the command router and can work with the microphone off."""
        if self.memory_ticket is not None:
            return
        handoff = self.typed_followup
        self.clear_context()
        self.cancel_followup(keep_context=self.action is not None and not self.action_complete)
        self.intent_active = False
        continuation = None
        if (
            handoff is not None
            and time.monotonic() < handoff[0]
            and not self.tasks.paused
            and not self.tasks.queued
            and not self.tasks.hidden
            and self.action is None
            and os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
            and self.typed_followup_preferences() == handoff[1]
        ):
            continuation = handoff[2]
        self.handle_command(text, typed=True, typed_continuation=continuation)

    def basic_guest_request(self, text, control):
        self.tasks.hidden = True
        if self.tasks.queued:
            self.tasks.paused = True
        self.publish_tasks()
        self.clear_context()
        self.action_can_follow = False
        if self.action is not None:
            # The older action can finish, but a guest cannot see the
            # owner's request or its subsequent output.
            self.action_hidden = True
        self.clear_request()
        self.last_status = ("working", "Working in the background", "")
        if control in {"stop", "sleep", "pause"}:
            if control == "pause":
                self.pause()
            else:
                self.stop()
                if control == "sleep":
                    self.idle()
            return
        if control == "speaker_status":
            self.result("done", "I couldn't confirm a voice match for this request.")
            return
        if control == "pause_tasks":
            self.tasks_explicitly_held = True
            self.tasks.paused = True
            self.discard_standby()
            self.cancel_followup()
            self.interrupt_task()
            self.clear_ink()
            self.result("paused", "Session paused")
            return
        if control == "enroll":
            self.result("done", "Type Enroll my voice in the Freefall bar to begin.")
            return
        if control == "help":
            self.result("done", "Happy to help with the time, date, arithmetic, or stopping the microphone.")
            return
        # Guests never enter the general dispatcher. Reject the calculator
        # launch prefix using its own grammar and evaluate pure arithmetic.
        sys.path.insert(0, str(VOICE_DIR))
        try:
            import calculator
            import local_actions
        finally:
            sys.path.pop(0)
        answer = local_actions.time_or_date(text)
        if answer is None:
            normalized = " ".join(text.casefold().split()).rstrip("?! .")
            normalized = calculator._POLITE_PREFIX.sub("", normalized)
            normalized = calculator._POLITE_SUFFIX.sub("", normalized)
            if not calculator.CALCULATOR_PREFIX.match(normalized):
                answer = calculator.calculate(text)
        if answer is None:
            self.result("error", "I can help with the time, date or arithmetic. Other requests need the owner.")
        else:
            self.result("error" if answer == "Cannot divide by zero." else "done", answer)

    def handle_command(
        self,
        text,
        *,
        typed=False,
        followup=False,
        grounded_followup=False,
        speaker=None,
        queued_request=None,
        interrupted_request=None,
        typed_continuation=None,
    ):
        if (
            self.closed
            or self.locked
            or self.memory_ticket is not None
            or (self.paused and not typed and queued_request is None)
            or not isinstance(text, str)
        ):
            return
        raw_text = text.lstrip()
        exact_draft = draft_request.parse(raw_text) is not None
        text = raw_text if exact_draft else raw_text.rstrip()
        original = text
        if typed and not exact_draft and len(text) <= MAX_REQUEST:
            text = normalize_typed_command(text)
        if not text or len(text) > MAX_REQUEST:
            self.clear_context()
            self.result("error", "That request could not be recognized.", "Try a short command.")
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        control = control_command(original)
        if control is None and (
            self.tasks.queued or interrupted_request is not None or self.action is not None and not self.action_complete
        ):
            if cancelled_launch_report(original):
                control = "stop"
            elif queued_request is None and pending_stop_hold(original, spoken=not typed):
                control = "pause_tasks"
        if self.calibrating and control not in {"stop", "pause", "sleep", "settings", "end"}:
            return
        if not typed and speaker not in (None, "owner"):
            self.basic_guest_request(text, control)
            return
        self.tasks.hidden = False
        self.publish_tasks()
        if control in {"pause_tasks", "resume_tasks", "skip", "clear_queue", "end"}:
            self.session_control({"pause_tasks": "pause", "resume_tasks": "resume"}.get(control, control))
            return
        held_redirect = False
        if control is None and queued_request is None and (redirect := redirect_text(original)) is not None:
            typed_continuation = None
            held_redirect = self.tasks.paused and (
                self.tasks_explicitly_held or not redirect and interrupted_request is not None
            )
            if not held_redirect:
                self.discard_work()
            self.cancel_followup()
            self.clear_request()
            if not redirect:
                self.spoken_result("listening", "Which target did you mean?", eligible=not typed and not held_redirect)
                return
            text = redirect
            original = redirect
            followup = False
            interrupted_request = None
        local = os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
        metadata = {} if typed else {"voice": True}
        private = exact_draft or private_request(original) or private_request(text)
        open_memory = local and not typed and not private and speaker is None and spoken_memory_enabled()
        if control is None:
            request = queued_request or Request(original if typed else text, typed, followup, speaker, private)
            targets_interruption = (
                interrupted_request is not None and request.correction and interrupted_request.speaker == speaker
            )
            if interrupted_request is not None:
                fresh_launch = (
                    not targets_interruption
                    and not self.tasks.queued
                    and not self.tasks.paused
                    and not request.private
                    and is_standalone_launch(text)
                )
                if fresh_launch:
                    self.clear_context()
                    followup = False
                    request = replace(request, followup=False)
                elif not targets_interruption or interrupted_request.private or request.private:
                    self.clear_context()
                    self.spoken_result(
                        "paused", "I stopped the previous action. What should I do next?", eligible=not typed
                    )
                    return
                if not self.tasks_explicitly_held:
                    self.tasks.paused = False
            if targets_interruption and not interrupted_request.private:
                previous = command_learning.previous(command_prefix(interrupted_request.text)) or ""
                request = replace(request, previous=previous)
            if queued_request is None and (self.action is not None or self.tasks.paused or self.tasks.queued):
                # Only a same-result reply may survive the short wait for
                # that completed child's exit. A waiting independent request
                # must never borrow a later task's player or correction data.
                narrow_followup = self.action_complete and not self.tasks.paused and not self.tasks.queued
                if request.followup and not narrow_followup:
                    request = replace(request, followup=False)
                    self.session_app = False
                if targets_interruption:
                    self.enqueue_task(request, first=True)
                else:
                    self.queue_request(request, replace_held=held_redirect)
                return
            self.tasks.active = request
            self.publish_tasks()
            if not private and request.previous and command_learning.replacement(command_prefix(text)):
                metadata["previous_command"] = request.previous
        if local and typed and not private and control is None and queued_request is None and typed_continuation:
            point_ref = typed_continuation.get("point_ref")
            if (
                point_ref is not None
                and grounded.matches(text)
                and self.point_followup_enabled()
                and grounded.valid(point_ref)
            ):
                typed_continuation = {"point_ref": point_ref}
            else:
                typed_continuation = {key: value for key, value in typed_continuation.items() if key != "point_ref"}
            if clean_turn({"question": text, "answer": "Okay."}) is not None:
                if typed_continuation:
                    metadata.update(typed_continuation, typed_continuation=True)
        elif local and (typed or speaker == "owner" or open_memory) and not private:
            metadata["personal"] = True
        channel_reply = False
        app_reply = self.session_app and followup and not typed and self.session_speaker == speaker
        if (
            grounded_followup
            and followup
            and not typed
            and not private
            and self.session_speaker == speaker
            and control is None
            and queued_request is None
            and grounded.matches(text)
            and (point_ref := self.current_point()) is not None
        ):
            metadata = {"voice": True, "point_ref": point_ref}
        elif followup and not typed and not private and self.session_speaker == speaker:
            if app_reply and local and not control:
                canonical = app_followup(text)
                if canonical is not None:
                    text = canonical
            if (
                self.session_channel
                and local
                and not control
                and self.session_personal == (metadata.get("personal") is True)
                and clean_turn({"question": text, "answer": "Okay."}) is not None
            ):
                canonical = channel_followup(text)
                if isinstance(canonical, str) and 0 < len(canonical) <= MAX_REQUEST:
                    text = canonical
                    channel_reply = True
            if self.session_player is not None:
                metadata["preferred"] = self.session_player
            if self.session_screen_context:
                metadata["screen_context"] = True
            if self.session_correction_key is not None:
                metadata["correction_key"] = self.session_correction_key
            if (
                "previous_command" not in metadata
                and self.session_previous_command
                and command_learning.replacement(command_prefix(text))
            ):
                metadata["previous_command"] = self.session_previous_command
            if (
                self.session_conversation is not None
                and not self.session_screen_context
                and control is None
                and local
                and (not self.session_personal or metadata.get("personal") is True)
                and clean_turn({"question": text, "answer": "Okay."}) is not None
            ):
                metadata["conversation"] = self.session_conversation
        self.clear_context()
        if control == "stop":
            self.stop()
        elif control == "sleep":
            self.stop()
            self.idle()
        elif control == "pause":
            self.pause()
        elif control == "settings":
            self.settings()
        elif control == "calibrate":
            self.calibrate()
        elif control == "enroll":
            if typed:
                self.calibrate(enroll=True)
            else:
                self.result("done", "Type Enroll my voice in the Freefall bar to begin.")
        elif control == "speaker_status":
            if typed:
                answer = "Voice matching needs a spoken request. Open Memory & voice for enrollment."
            elif speaker == "owner":
                answer = "Yes, your voice matched for that request. I'm listening."
            else:
                answer = "Voice matching isn't enrolled yet. Open Memory & voice to enroll."
            self.session_speaker = speaker if not typed else None
            self.spoken_result("done", answer, eligible=not typed)
        elif control == "help":
            self.spoken_result(
                "done",
                "At your service. Ask a question, open an app, or tell me what you want done.",
                "Try Learn my voice to improve recognition. Say Go to sleep when you’re finished.",
                eligible=not typed,
            )
        else:
            self.cancel_followup(keep_context=True)
            self.clear_request()
            self.action_started = time.monotonic()
            self.action_complete = False
            self.action_can_follow = not typed
            self.action_channel_reply = channel_reply
            self.action_app_reply = app_reply
            self.action_local = local
            self.action_player = valid_player(metadata.get("preferred"))
            self.dictating = contains_dictation_request(text)
            if not typed and not self.dictating:
                self.action_speaker = speaker
                self.action_personal = metadata.get("personal") is True
                if not private:
                    self.action_previous_command = command_learning.previous(command_prefix(text))
                    if clean_turn({"question": text, "answer": "Okay."}) is not None:
                        self.action_question = text
            self.heard_command = text if not private and len(text) <= 120 else ""
            visible = text
            if private:
                visible = "Inserting dictated text" if self.dictating else request.label
            self.last_status = ("working", visible, "Working on your request")
            self.show(*self.last_status)
            self.request_metadata = metadata
            self.refresh_stop_monitor(for_action=True)
            if self.ink is not None:
                self.ink.hide()
                self.ink_hidden = True
            try:
                self.launch("action", ["/usr/bin/python3", "-I", "-u", str(VOICE_DIR / "action.py")], text)
            except OSError:
                self.release_ink()
                self.finish_task("Couldn't start")
                self.spoken_result("error", "Could not start the request.", eligible=self.action_can_follow)
            else:
                if not typed and local and not private:
                    self.arm_during_action()
            finally:
                self.request_metadata = {}

    def queue_request(self, request, *, replace_held=False):
        if request.correction or replace_held:
            if self.tasks_explicitly_held:
                if not request.private:
                    for index in range(len(self.tasks.queued) - 1, -1, -1):
                        old = self.tasks.queued[index]
                        if old.speaker == request.speaker and not old.private:
                            self.tasks.queued[index] = request
                            self.publish_tasks()
                            self.restore_task_status()
                            return
                self.enqueue_task(request)
                return
            if self.tasks.queued and self.tasks.queued[-1].speaker == request.speaker:
                old = self.tasks.queued[-1]
                previous = "" if old.private else command_learning.previous(command_prefix(old.text)) or ""
                self.tasks.replace_last(replace(request, previous=previous))
                self.publish_tasks()
                self.restore_task_status()
                return
            active = self.tasks.active
            if active is not None and active.speaker == request.speaker and not self.action_complete:
                previous = "" if active.private else command_learning.previous(command_prefix(active.text)) or ""
                corrected = replace(request, previous=previous)
                if self.tasks.enqueue(corrected, first=True):
                    self.interrupt_task()
                    self.show("working", "Stopping the current request", "The correction is queued.")
                    self.publish_tasks()
                    return
        self.enqueue_task(request)

    def enqueue_task(self, request, *, first=False):
        if not self.tasks.enqueue(request, first=first):
            self.result("error", "Queue is full", "Wait for a request to finish or clear the queue.")
        else:
            self.restore_task_status()
        self.publish_tasks()

    def restore_task_status(self):
        if self.tasks.paused:
            self.show("paused", "Session paused", "Resume to continue queued requests.")
        elif self.action_interrupted:
            self.show("working", "Stopping the prior request", "Your next request is queued.")
        elif self.action is not None:
            self.show(*self.last_status)

    def calibrate(self, *, enroll=False):
        self.cancel_followup()
        if self.paused or self.locked or self.closed:
            self.result("error", "Resume the microphone to calibrate your voice.")
            return
        if self.microphone and (self.microphone[1] or not self.microphone[2]):
            self.result("error", "Microphone unavailable.", "Check your microphone and try again.")
            return
        self.stop_child("action", blocking=True)
        self.finish_task("Interrupted")
        self.stop_child("listener", blocking=True)
        self.listener_ready = False
        self.intent_active = False
        self.clear_request()
        self.discard_standby()
        self.calibrating = True
        self.retry_at = 0.0
        self.action_started = time.monotonic()
        self.action_complete = False
        self.last_status = ("working", "Preparing voice enrollment" if enroll else "Preparing voice calibration", "")
        self.show(*self.last_status)
        self.refresh_stop_monitor()
        try:
            if enroll:
                self.launch(
                    "action",
                    [
                        str(self.root / "wake/venv/bin/python"),
                        "-I",
                        "-u",
                        str(VOICE_DIR / "speaker_setup.py"),
                        "--model-dir",
                        str(self.root / "wake/model"),
                    ],
                )
            else:
                self.launch("action", [str(self.root / "venv/bin/python"), "-I", "-u", str(VOICE_DIR / "accent.py")])
        except OSError:
            self.calibrating = False
            self.result("error", "Could not start voice calibration.")
            self.start_listener()

    def reset_input_gate(self):
        self.action_input_depth = 0
        self.input_tickets.clear()
        self.last_input_ticket = 0
        self.restore_capture()

    def restore_capture(self):
        if self.capture_hidden:
            self.capture_hidden = False
            reveal = not (self.locked or self.closed or self.memory_ticket is not None)
            self.overlay.capture(False, reveal=reveal)

    def deny_input(self):
        self.interrupt_task()
        self.clear_ink()
        if self.tasks.queued:
            self.tasks.paused = True
            self.publish_tasks()
        self.result("error", "Screen control was interrupted.")

    def input_event(self, event, received_at):
        scope, phase = event["event"].rsplit("_", 1)
        ticket = event.get("ticket")
        if not self.action_gate:
            if scope != "input" or ticket is not None:
                return
            if phase == "end":
                self.action_input_depth = max(0, self.action_input_depth - 1)
            elif not self.action_complete and not self.action_hidden:
                self.action_input_depth += 1
                if self.intent_active:
                    self.interrupt_input_for_voice()
            return
        if self.action is None or self.action_complete:
            return
        if type(ticket) is not int or not 1 <= ticket <= MAX_INPUT_TICKET:
            self.deny_input()
            return
        if phase == "end":
            if not self.input_tickets or self.input_tickets[-1] != (scope, ticket):
                self.deny_input()
                return
            self.input_tickets.pop()
            if scope == "input":
                self.action_input_depth -= 1
            elif not any(item_scope == "capture" for item_scope, _ in self.input_tickets):
                self.restore_capture()
            return
        self.approve_input(scope, ticket, received_at)

    def approve_input(self, scope, ticket, received_at):
        if (
            ticket != self.last_input_ticket + 1
            or len(self.input_tickets) >= MAX_INPUT_DEPTH
            or self.closed
            or self.locked
            or self.tasks.paused
            or self.action_hidden
            or self.calibrating
            or self.memory_ticket is not None
            or self.tasks.active is None
            or getattr(self.overlay, "_typing", False)
            or received_at is None
            or not 0 <= time.monotonic() - received_at < INPUT_APPROVAL_TIMEOUT_SECONDS
        ):
            self.deny_input()
            return
        if self.intent_active or self.wake_waiting():
            self.interrupt_input_for_voice()
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        if scope == "capture" and not self.capture_hidden:
            capture = getattr(self.overlay, "capture", None)
            if capture is None:
                self.deny_input()
                return
            try:
                self.capture_hidden = capture(True)
            except Exception:
                self.capture_hidden = True
                self.deny_input()
                return
            if not self.capture_hidden:
                self.deny_input()
                return
        if time.monotonic() - received_at >= INPUT_APPROVAL_TIMEOUT_SECONDS:
            self.deny_input()
            return
        if self.wake_waiting():
            self.interrupt_input_for_voice()
            return
        process = self.action
        if process.poll() is not None:
            self.deny_input()
            return
        try:
            process.stdin.write(f"allow {ticket}\n")
            process.stdin.flush()
        except (AttributeError, OSError, ValueError):
            self.deny_input()
            return
        self.last_input_ticket = ticket
        self.input_tickets.append((scope, ticket))
        if scope == "input":
            self.action_input_depth += 1

    def action_event(self, event: dict, received_at=None, *, completed_point=None):
        name = event["event"]
        if self.action_interrupted:
            if name == "exit":
                self.action_interrupted = False
                self.action_complete = True
                self.action = None
                self.action_gate = False
                self.reset_input_gate()
                self.action_started = 0.0
                self.calibrating = False
                self.action_hidden = False
                self.release_ink()
                self.refresh_stop_monitor()
                if not self.drain_tasks() and not self.intent_active and self.state == "working":
                    self.idle()
            return
        if name in {"input_begin", "input_end", "capture_begin", "capture_end"}:
            self.input_event(event, received_at)
            return
        if self.action_hidden:
            if name in {"done", "error"}:
                self.action_complete = True
                self.finish_task("Done" if name == "done" else "Failed")
                return
            if name == "status":
                return
            if name == "exit":
                # Reap and release the stop monitor normally, without
                # presenting an old result or rearming its conversation.
                self.action_complete = True
                self.action_hidden = False
                self.finish_task("Ended")
                self.clear_request()
        if name == "ink":
            if not self.tasks.hidden:
                self.apply_ink(event.get("instruction"))
            return
        text = event.get("text", "")
        detail = event.get("detail", "")
        text = text[:MAX_RESULT] if isinstance(text, str) else ""
        detail = detail[:MAX_RESULT] if isinstance(detail, str) else ""
        active_private = self.tasks.active is not None and self.tasks.active.private
        if self.dictating:
            draft_status = (
                text
                if name == "status"
                and text in DRAFT_PROGRESS
                and active_private
                and self.action_local
                and self.action_gate
                and any(scope == "input" for scope, _ in self.input_tickets)
                and not self.tasks.active.typed
                and draft_request.parse(self.tasks.active.text) is not None
                else ""
            )
            if name == "status":
                text = draft_status or "Inserting dictated text"
                detail = DRAFT_PROGRESS.get(draft_status, "")
            else:
                text = "Text inserted." if name == "done" else "Could not insert dictated text."
                reason = event.get("dictation_reason")
                detail = DICTATION_FAILURES.get(reason, "") if name == "error" and isinstance(reason, str) else ""
        elif active_private:
            text = {
                "status": "Working on a private request",
                "done": "Private request completed.",
                "error": "Could not complete the private request.",
            }.get(name, "")
            detail = ""
        if name == "status" and not self.action_complete:
            self.last_status = ("working", text, detail)
            if not self.intent_active:
                self.show(*self.last_status)
        elif name in {"done", "error"} and not self.action_complete:
            if self.action_gate and self.input_tickets:
                self.deny_input()
                return
            self.action_complete = True
            self.reset_input_gate()
            takeover = name == "error" and event.get("interrupted") is True
            private_request = self.tasks.active is None or self.tasks.active.private
            outcome = "Interrupted" if takeover else "Done" if name == "done" else "Failed"
            self.finish_task(outcome)
            if takeover:
                self.tasks.paused = bool(self.tasks.queued)
                self.action_can_follow = False
                if self.followup_open:
                    self.cancel_followup(keep_context=True)
                self.clear_ink()
                self.publish_tasks()
            can_ask = (
                name == "error"
                and self.action_can_follow
                and not self.tasks.queued
                and self.action_local
                and os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
                and not self.dictating
                and not self.calibrating
                and not event.get("screen_context")
                and not event.get("unknown_app_key")
                and not event.get("local_chat")
                and not event.get("player")
            )
            channel_question = (
                can_ask
                and event.get("clarify_channel") is True
                and event.get("text") == "Which YouTube channel did you mean?"
                and not self.action_channel_reply
            )
            app_question = (
                can_ask
                and not private_request
                and not self.intent_active
                and not self.tasks.paused
                and not self.action_app_reply
                and event.get("clarify_app") is True
                and event.get("text") == APP_QUESTION
            )
            clarification = channel_question or app_question
            if clarification:
                # Discard the ambiguous request and use only the fixed question.
                self.heard_command = ""
                self.action_question = ""
                self.action_previous_command = ""
                detail = "Say the app name." if app_question else "Say the channel name or handle."
            if self.heard_command:
                heard = f"You said “{self.heard_command}”"
                detail = f"{detail}\n{heard}" if detail else heard
            self.last_status = (name, text, detail)
            self.clear_context()
            if self.action_can_follow and not self.dictating and not active_private and not self.tasks.queued:
                self.session_previous_command = self.action_previous_command
                self.session_speaker = self.action_speaker
                self.session_personal = self.action_personal
                self.session_channel = channel_question
                self.session_app = app_question
                if name == "done":
                    self.session_player = valid_player(event.get("player"))
                    self.session_screen_context = event.get("screen_context") is True
                    if (
                        event.get("local_chat") is True
                        and os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
                        and not self.session_screen_context
                        and self.session_player is None
                        and not self.calibrating
                        and (
                            not self.action_personal
                            or self.action_speaker == "owner"
                            or (self.action_speaker is None and spoken_memory_enabled())
                        )
                        and self.action_question
                        and len(text) <= 400
                    ):
                        self.session_conversation = clean_turn({"question": self.action_question, "answer": text})
                else:
                    if event.get("retain_media_context") is True and not clarification:
                        # Use the selector supplied to this action. An error
                        # cannot introduce a new player for a spoken retry.
                        self.session_player = self.action_player
                    key = event.get("unknown_app_key")
                    if isinstance(key, str) and re.fullmatch(r"[0-9a-f]{64}", key):
                        self.session_correction_key = key
            if not self.intent_active and self.tasks.queued:
                self.result(name, text or ("Completed." if name == "done" else "The request failed."), detail)
            elif not self.intent_active:
                self.spoken_result(
                    name,
                    text or ("Completed." if name == "done" else "The request failed."),
                    detail,
                    eligible=self.action_can_follow,
                    clarification=clarification,
                )
                if (
                    name == "done"
                    and completed_point is not None
                    and self.followup_token is not None
                    and self.followup_deadline is not None
                    and grounded.valid(completed_point)
                ):
                    self.session_point = self.followup_deadline, completed_point.copy()
            self.action_previous_command = ""
            self.action_question = ""
            self.action_player = None
            self.action_speaker = None
            self.action_personal = False
            self.action_channel_reply = False
            self.action_app_reply = False
            self.action_local = False
        elif name == "exit":
            self.action = None
            self.action_gate = False
            self.reset_input_gate()
            self.release_ink()
            was_calibrating = self.calibrating
            self.calibrating = False
            self.action_previous_command = ""
            self.action_question = ""
            self.action_player = None
            self.action_speaker = None
            self.action_personal = False
            self.action_channel_reply = False
            self.action_app_reply = False
            self.action_local = False
            if not self.action_complete:
                self.action_complete = True
                self.finish_task("Failed")
                if self.tasks.queued:
                    self.tasks.paused = True
                    self.publish_tasks()
                self.last_status = ("error", "The request ended unexpectedly.", "Say Freefall to try again.")
                if not self.intent_active:
                    self.spoken_result(*self.last_status, eligible=self.action_can_follow)
            self.action_started = 0.0
            self.refresh_stop_monitor()
            self.refresh_standby()
            if was_calibrating:
                self.retry_at = 0.0
                self.start_listener()
            self.drain_tasks()

    def stop(self):
        if self.closed or self.locked or self.memory_ticket is not None:
            return
        self.discard_standby()
        self.talk_until = 0.0
        was_listening = self.intent_active
        was_calibrating = self.calibrating
        self.cancel_followup()
        if was_listening:
            self.intent_active = False
            self.listener_ready = False
            self.stop_child("listener")
            self.retry_at = 0.0
            self.start_listener()
        self.tasks.queued.clear()
        self.tasks.paused = False
        self.tasks_explicitly_held = False
        if was_calibrating:
            self.stop_child("action", blocking=True)
        else:
            self.interrupt_task()
        self.clear_ink()
        self.publish_tasks()
        self.refresh_stop_monitor()
        self.clear_request()
        self.result(
            "done", "Stopped", "Type a new request." if self.paused else "Say Freefall to start another request."
        )
        if was_calibrating:
            self.retry_at = 0.0
            self.start_listener()

    def pause(self):
        self.talk_until = 0.0
        self.cancel_followup()
        self.paused = True
        self.discard_standby()
        self.intent_active = False
        self.listener_ready = False
        self.stop_child("listener")
        if self.calibrating:
            self.stop_child("action", blocking=True)
        if self.action:
            self.show(*self.last_status)
        else:
            self.close_stop_monitor()
            self.clear_request()
            self.show("paused")

    def resume(self):
        if self.closed or self.memory_ticket is not None:
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        self.paused = False
        self.refresh_stop_monitor()
        self.retry_at = 0.0
        self.retry_delay = 1
        if not self.listener or not self.listener_ready:
            self.reconnect_listener()
        elif not self.intent_active and not self.action:
            self.idle()
        self.next_device_poll = 0.0
        self.publish_status()

    def toggle_pause(self):
        if self.paused:
            self.resume()
        else:
            self.pause()

    def memory_can_enroll(self, ticket):
        return (
            ticket is self.memory_ticket
            and not (self.paused or self.closed or self.locked or self.action or self.intent_active)
            and not self.locked_now()
            and not (self.microphone and (self.microphone[1] or not self.microphone[2]))
        )

    def finish_memory_panel(self, ticket):
        if ticket is not self.memory_ticket:
            return False
        self.memory_ticket = None
        if self.closed or self.locked:
            return False
        if self.locked_now():
            self.apply_lock(True)
            return False
        if self.paused:
            self.idle()
        else:
            self.retry_at = 0.0
            self.refresh_stop_monitor()
            self.start_listener()
        return False

    def memory_panel_closed(self, ticket):
        if ticket is not self.memory_ticket:
            return
        self.memory_panel = None
        # Enrollment follows on_close synchronously. Delay mic restoration
        # until GTK's next idle turn so that enrollment owns the microphone.
        self.glib.idle_add(self.finish_memory_panel, ticket)

    def memory_panel_enroll(self, ticket):
        if self.memory_panel is not None or not self.memory_can_enroll(ticket):
            return
        self.memory_ticket = None
        self.submit("enroll my voice")

    def close_memory_panel(self):
        panel, self.memory_panel = self.memory_panel, None
        self.memory_ticket = None
        if panel is not None:
            panel.close()

    def open_memory_panel(self):
        if self.closed or self.locked or self.action or self.intent_active or self.calibrating:
            return
        if self.memory_ticket is not None:
            return
        if self.locked_now():
            self.apply_lock(True)
            return
        ticket = object()
        self.memory_ticket = ticket
        self.overlay.window.hide()
        self.cancel_followup()
        self.discard_standby()
        self.stop_child("listener", blocking=True)
        self.listener_ready = False
        self.intent_active = False
        self.close_stop_monitor()
        self.clear_request()
        close_input = getattr(self.overlay, "close_input_for_lock", None)
        if close_input is not None:
            close_input()
        self.show("paused")
        try:
            sys.path.insert(0, str(VOICE_DIR))
            try:
                from memory_panel import MemoryPanel
            finally:
                sys.path.pop(0)
            self.memory_panel = MemoryPanel(
                on_close=lambda: self.memory_panel_closed(ticket),
                on_enroll=lambda: self.memory_panel_enroll(ticket),
                can_enroll=lambda: self.memory_can_enroll(ticket),
            )
            self.memory_panel.present()
        except Exception:
            panel, self.memory_panel = self.memory_panel, None
            try:
                if panel is not None:
                    panel.close()
            finally:
                self.finish_memory_panel(ticket)
            if not self.locked and not self.closed:
                self.result("error", "Could not open the privacy panel.")

    def settings(self):
        if self.memory_ticket is not None or self.locked or self.locked_now():
            return
        self.stop_child("action", blocking=True)
        self.finish_task("Interrupted")
        self.tasks.queued.clear()
        self.publish_tasks()
        self.pause()
        try:
            self.popen(
                [
                    "/usr/bin/systemd-run",
                    "--user",
                    "--collect",
                    "--quiet",
                    "--service-type=exec",
                    "--",
                    str(Path.home() / ".local/bin/freefall"),
                    "settings",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except OSError:
            self.result(
                "error", "Unable to open Freefall settings.", "Resume the microphone to use wake-word listening."
            )

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.close_memory_panel()
        self.discard_standby()
        self.stop_child("action", blocking=True)
        self.clear_ink()
        self.tasks.reset()
        self.stop_child("listener", blocking=True)
        self.close_stop_monitor()
        self.overlay.close()
        if self.status_path is not None:
            try:
                self.status_path.unlink(missing_ok=True)
            except OSError:
                pass


def main() -> int:
    # Import GTK only at the executable entry point, allowing hermetic tests.
    sys.path.insert(0, str(VOICE_DIR))
    from overlay import Overlay, Gtk, GLib

    root = Path(os.environ.get("FREEFALL_ROOT", str(Path.home() / ".local/opt/freefall")))
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    status_path = Path(runtime) / "freefall-voice-state.json" if runtime else None
    coordinator = Coordinator(GLib, Overlay, root, status_path=status_path)

    def quit_app():
        coordinator.close()
        Gtk.main_quit()
        return False

    def pause_app():
        coordinator.pause()
        return True

    def resume_app():
        coordinator.resume()
        return True

    def talk_app(_signum, _frame):
        GLib.idle_add(coordinator.talk)

    signal.signal(TALK_SIGNAL, talk_app)
    for signum, callback in (
        (signal.SIGTERM, quit_app),
        (signal.SIGINT, quit_app),
        (signal.SIGUSR1, resume_app),
        (signal.SIGUSR2, pause_app),
    ):
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signum, callback)
    coordinator.start()
    try:
        Gtk.main()
    finally:
        coordinator.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
