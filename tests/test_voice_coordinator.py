"""Regression tests for the hands-free coordinator without GTK or microphone access."""

import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


MODULE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/freefall_voice.py"
spec = importlib.util.spec_from_file_location("freefall_voice", MODULE)
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)


class Glib:
    def timeout_add(self, *_args):
        return 1

    def source_remove(self, _id):
        pass


class Overlay:
    def __init__(self, *_):
        self.window = self
        self.states = []
        self.hidden = False

    def show(self, *args, **kwargs):
        self.hidden = False
        self.states.append(args)
        self.mic_paused = kwargs.get("mic_paused", False)

    def hide(self):
        self.hidden = True

    def preview(self, text):
        self.preview_text = text

    def close(self):
        pass


@pytest.fixture
def coordinator(monkeypatch):
    c = voice.Coordinator(Glib(), Overlay, Path("/fake/root"), lock_check=lambda: False)
    c.listener = object()
    c.listener_ready = True
    launched = []

    def launch(kind, argv, request=None):
        process = object()
        setattr(c, kind, process)
        launched.append((kind, argv, request))
        return process

    c.launch = launch
    c.launched = launched
    monkeypatch.setattr(voice, "terminate", lambda process, **kwargs: None)
    return c


@pytest.mark.parametrize(
    "phrase,expected",
    [
        ("Please stop!", "stop"),
        ("Freefall, stop listening.", "pause"),
        ("Open Freefall settings", "settings"),
        ("Open settings", None),
        ("What can you do?", "help"),
        ("Type stop listening", None),
        ("Open the calculator and add 2 plus 3.", None),
    ],
)
def test_controls(phrase, expected):
    assert voice.control_command(phrase) == expected


def test_command_auto_dispatches_without_manual_step(coordinator):
    c = coordinator
    c.on_event("listener", c.listener, {"event": "wake"})
    c.on_event("listener", c.listener, {"event": "thinking"})
    c.on_event("listener", c.listener, {"event": "command", "text": "Open Calculator"})
    assert c.launched[-1][0] == "action"
    assert c.launched[-1][2] == "Open Calculator"
    assert c.overlay.states[-1][0] == "working"
    c.on_event("action", c.action, {"event": "done", "text": "Opened Calculator"})
    assert c.overlay.states[-1] == ("done", "Opened Calculator", "You said “Open Calculator”")


def test_confirmed_wake_reopens_listening_for_the_same_request(coordinator):
    c = coordinator
    c.on_event("listener", c.listener, {"event": "wake"})
    c.on_event("listener", c.listener, {"event": "thinking"})
    c.on_event("listener", c.listener, {"event": "wake"})
    assert c.intent_active and c.intent_token is None
    assert c.overlay.states[-1] == ("listening", "Listening to your request", "Go ahead with your request.")
    assert not c.launched
    c.on_event("listener", c.listener, {"event": "command", "text": "Open Firefox"})
    assert [request for _, _, request in c.launched] == ["Open Firefox"]


@pytest.mark.parametrize("acknowledged, token", [(True, 1), (False, 1), (True, 2), (True, None)])
def test_capture_resumes_only_for_matching_acknowledged_followup(coordinator, monkeypatch, acknowledged, token):
    c = coordinator
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    c.listener = SimpleNamespace(stdin=io.StringIO())
    assert c.arm_followup()
    if acknowledged:
        c.listener_event({"event": "armed", "token": 1, "deadline": 114.0})
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "thinking", "token": 1})
    c.listener_event({"event": "wake", "token": token})
    should_resume = acknowledged and token == 1
    assert c.state == ("listening" if should_resume else "thinking")
    assert c.preview_token == (1 if should_resume else None)
    assert c.intent_token == c.followup_token == 1
    assert c.intent_active
    assert c.next_token == 1
    assert not c.launched
    monkeypatch.setattr(c.glib, "idle_add", lambda *_args: None, raising=False)
    c.post_child_event("listener", c.listener, {"event": "wake", "token": token})
    assert not c.wake_waiting()


@pytest.mark.parametrize(
    "reason, expected",
    [
        ("focus", "Focus an editable text field and try again."),
        ("unsupported", "This field doesn't support dictation."),
        ("protected", "Freefall skips protected fields."),
        ("<private text>", ""),
        (["focus"], ""),
    ],
)
def test_dictation_guidance_never_repeats_private_payload(coordinator, reason, expected):
    c = coordinator
    c.on_event("listener", c.listener, {"event": "wake"})
    c.on_event("listener", c.listener, {"event": "command", "text": "Can you just type private words"})
    assert c.dictating
    assert c.heard_command == ""
    assert c.action_question == ""
    c.on_event(
        "action",
        c.action,
        {"event": "error", "text": "private words", "detail": "private words", "dictation_reason": reason},
    )
    assert c.overlay.states[-1] == ("error", "Could not insert dictated text.", expected)
    assert "private words" not in str(c.overlay.states)


@pytest.mark.parametrize(
    "utterance",
    [
        "Would you mind typing Private notes",
        "I’d like you to type Private notes",
        "Open Firefox and then would you mind typing Private notes",
        "Open Firefox. I’d like you to type Private notes",
        "Open Firefox to type Private notes",
        "Please paste Private notes",
        "Write Private notes in the active field",
    ],
)
def test_literal_payload_never_reaches_overlay_queue_or_followup_context(coordinator, monkeypatch, utterance):
    c = coordinator
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: False)
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": "Open Firefox"})
    assert c.overlay.preview_text == "Open Firefox"
    c.listener_event({"event": "partial", "text": utterance})
    assert c.overlay.preview_text == ""
    c.intent_active = False

    c.session_conversation = {"question": "Before", "answer": "Earlier"}
    c.session_player = "spotify"
    c.session_screen_context = True
    metadata = {}

    def launch(kind, _argv, _request):
        metadata.update(c.request_metadata)
        setattr(c, kind, object())

    c.launch = launch
    c.handle_command(utterance, followup=True)
    assert metadata == {"voice": True}
    assert c.tasks.active.label == "Private request"
    assert c.action_question == c.heard_command == ""
    c.action_event({"event": "status", "text": "Private notes", "detail": "Private notes"})
    c.action_event({"event": "error", "text": "Private notes", "detail": "Private notes", "dictation_reason": "mixed"})
    assert "Private notes" not in str(c.overlay.states)
    assert "Private notes" not in str(c.tasks.view())
    assert "separate request" in c.overlay.states[-1][2]


@pytest.mark.parametrize(
    "utterance, expected",
    [
        ("Would you mind just typing: Café, exactly.", ("type", ": Café, exactly.")),
        ("I’d like you to type HELLO.", ("type", " HELLO.")),
        ("I need you to dictate my notes", ("dictate", " my notes")),
        ("I'd like to have you enter this text: Hi", ("insert text", ": Hi")),
        ("Write exactly Hi", None),
        ("“Type Hi”", None),
    ],
)
def test_shared_dictation_parser_preserves_its_literal_suffix(utterance, expected):
    assert voice.dictation_leadin(utterance) == expected
    assert voice.contains_dictation_request(utterance)


@pytest.mark.parametrize("utterance", ["What type of battery?", "How do I type?", "How to type it?", "Write a poem."])
def test_shared_dictation_parser_leaves_questions_and_drafting_as_ordinary_requests(utterance):
    assert voice.dictation_leadin(utterance) is None
    assert not voice.contains_dictation_request(utterance)


def begin_app_clarification(c, monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: False)
    c.listener = SimpleNamespace(stdin=io.StringIO())
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "Open up my", "speaker": "owner"})
    c.action_event({"event": "error", "text": voice.APP_QUESTION, "clarify_app": True, "detail": "old fragment"})
    assert c.session_app
    assert c.overlay.states[-1] == ("listening", voice.APP_QUESTION, "")
    assert c.followup_token == 1
    c.action_event({"event": "exit"})
    return c


def test_app_clarification_accepts_one_matching_followup(coordinator, monkeypatch):
    c = begin_app_clarification(coordinator, monkeypatch)
    monkeypatch.setattr(voice, "app_followup", lambda text: "open browser" if text == "Browser" else None)
    c.listener_event({"event": "armed", "token": 1, "deadline": 114.0})
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "Browser", "speaker": "owner"})
    assert [request for _, _, request in c.launched] == ["Open up my", "open browser"]
    assert not c.session_app
    c.action_event({"event": "error", "text": voice.APP_QUESTION, "clarify_app": True})
    assert not c.session_app


@pytest.mark.parametrize("reply", ["Browser", "Open up my"])
def test_listener_finishes_an_incomplete_app_request_without_dispatching_fragment(coordinator, monkeypatch, reply):
    from test_freefall_capture_health import Spotter, pcm, voice as audio
    from test_freefall_retry import ScriptedTranscriber

    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: False)
    monkeypatch.setattr(voice, "app_followup", lambda text: "open browser" if text == "Browser" else None)
    monkeypatch.setattr(
        audio, "emit", lambda event, **fields: c.on_event("listener", c.listener, {"event": event, **fields})
    )
    listener = audio.Listener(
        Spotter(), ScriptedTranscriber("Hey Freefall, okay, can you just open up my…", reply, reply)
    )
    monkeypatch.setattr(listener, "retry_clip", lambda _: None)

    listener.begin("wake", pcm(10000) * 10)
    listener.voiced = 10
    listener.quiet = audio.INCOMPLETE_SILENCE_FRAMES
    listener.finish()
    assert not c.launched
    assert c.session_app and c.followup_token == 1
    assert c.overlay.states[-1] == ("listening", voice.APP_QUESTION, "")
    assert "open up my" not in str(c.overlay.states).lower()

    listener.arm(1, c.followup_deadline, 100.0)
    listener.begin("session", pcm(10000) * 10)
    listener.voiced = 10
    listener.quiet = audio.INCOMPLETE_SILENCE_FRAMES
    listener.finish()
    assert [request for _, _, request in c.launched] == (["open browser"] if reply == "Browser" else [])
    assert not c.session_app
    assert c.next_token == 1


@pytest.mark.parametrize("boundary", ["stale", "unacknowledged", "queued", "screen", "profile", "pause"])
def test_listener_app_clarification_keeps_existing_session_boundaries(coordinator, monkeypatch, boundary):
    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    assert c.arm_followup()
    c.session_screen_context = boundary == "screen"
    if boundary != "unacknowledged":
        c.listener_event({"event": "armed", "token": 1, "deadline": 114.0})
    if boundary == "queued":
        c.tasks.enqueue(voice.Request("Open Firefox", False, False, None, False))
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "thinking", "token": 1})
    c.paused = boundary == "pause"
    event = {"event": "empty", "reason": "incomplete_app_launch", "token": 2 if boundary == "stale" else 1}
    if boundary == "profile":
        event["speaker"] = "owner"
    c.listener_event(event)
    assert not c.launched and not c.session_app
    assert c.next_token == 1


@pytest.mark.parametrize("boundary", ["expired", "unarmed", "other_speaker", "private", "new_wake", "paused_queue"])
def test_app_clarification_respects_scope(coordinator, monkeypatch, boundary):
    c = begin_app_clarification(coordinator, monkeypatch)

    def invalid_followup(_text):
        pytest.fail("App clarification crossed a request boundary.")

    monkeypatch.setattr(voice, "app_followup", invalid_followup)
    if boundary != "unarmed":
        c.listener_event({"event": "armed", "token": 1, "deadline": 114.0})
    if boundary == "expired":
        c.listener_event({"event": "expired", "token": 1})
    if boundary == "paused_queue":
        c.tasks.paused = True
    fields = {} if boundary == "new_wake" else {"token": 1}
    c.listener_event({"event": "wake", **fields})
    c.listener_event(
        {
            "event": "command",
            "speaker": "guest" if boundary == "other_speaker" else "owner",
            "text": "Type private words" if boundary == "private" else "Browser",
            **fields,
        }
    )
    assert "open browser" not in [request for _, _, request in c.launched]


@pytest.mark.parametrize(
    "fields,title,detail",
    [
        (
            {"reason": "wake_unconfirmed"},
            "I couldn't confirm the wake phrase",
            "Say “Hey Freefall” to try again.",
        ),
        (
            {"reason": "incomplete_request"},
            "I only heard the start of that request.",
            "Say “Hey Freefall” and try again.",
        ),
        (
            {"reason": "no_request"},
            "I didn't hear a request",
            "Say Freefall and then your request.",
        ),
        (
            {"reason": "too_long"},
            "Your request was too long",
            "Say Freefall and try a shorter request.",
        ),
        (
            {"reason": "unintelligible"},
            "I couldn't understand your speech",
            "Say Freefall and try speaking clearly.",
        ),
        ({}, "No speech recognized", "Say Freefall and try again."),
        ({"reason": "unknown"}, "No speech recognized", "Say Freefall and try again."),
    ],
)
def test_empty_request_guidance_and_next_wake(coordinator, fields, title, detail):
    c = coordinator
    c.on_event("listener", c.listener, {"event": "wake"})
    c.on_event("listener", c.listener, {"event": "thinking"})
    c.on_event("listener", c.listener, {"event": "empty", "text": "private speech", **fields})
    assert c.overlay.states[-1] == ("error", title, detail)
    assert not c.intent_active
    assert c.result_timer is not None
    assert not c.launched
    assert "private speech" not in str(c.overlay.states)

    c.on_event("listener", c.listener, {"event": "command", "text": "stale request"})
    assert not c.launched
    c.clear_result()
    assert c.overlay.states[-1] == ("ready", "", "")
    assert c.heard_command == ""
    assert c.result_timer is None

    c.on_event("listener", c.listener, {"event": "wake"})
    assert c.overlay.states[-1][0] == "listening"
    c.on_event("listener", c.listener, {"event": "command", "text": "Open Calculator"})
    assert c.launched[-1][2] == "Open Calculator"
    assert not c.intent_active


def test_empty_request_restores_busy_action(coordinator):
    c = coordinator
    c.handle_command("Open Calculator")
    prior = c.action
    prior_status = c.last_status
    c.on_event("listener", c.listener, {"event": "wake"})
    c.on_event("listener", c.listener, {"event": "empty", "reason": "no_request"})
    assert c.action is prior
    assert c.overlay.states[-1] == prior_status
    assert not c.intent_active
    assert c.result_timer is None


def test_voice_stop_cancels_busy_request(coordinator):
    c = coordinator
    c.handle_command("Open Calculator")
    prior_action = c.action
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "cancel"})
    assert c.action is prior_action and c.action_interrupted
    c.on_event("action", prior_action, {"event": "done", "text": "Stale result"})
    assert c.overlay.states[-1][1] == "Stopped"
    c.on_event("action", prior_action, {"event": "exit"})
    assert c.action is None


def test_lock_clears_private_state_and_releases_microphone(coordinator):
    c = coordinator
    c.handle_command("Open Calculator")
    c.apply_lock(True)
    assert c.overlay.hidden
    assert c.listener is None and c.action is None
    assert c.last_status == ("working", "", "")
    c.apply_lock(False)
    assert not c.overlay.hidden
    assert c.launched[-1][0] == "listener"


@pytest.mark.parametrize(
    "comm,args,expected",
    [
        ("qs", [b"-p", b"/home/user/.config/quickshell/glyph/lock.qml"], True),
        ("quickshell", [b"--path", b"/home/user/.config/quickshell/glyph/lock.qml"], True),
        ("quickshell-bin", [b"-p", b"/home/user/.config/quickshell/glyph/lock.qml"], True),
        ("qs", [b"-p", b"/home/user/.config/quickshell/glyph/shell.qml"], False),
        ("qs", [b"-p", b"/home/user/.config/quickshell/glyph/lock.qml.bak"], False),
        ("qs", [b"/home/user/.config/quickshell/glyph/lock.qml"], False),
        ("qs", [b"-p"], False),
        ("hyprlock", [], True),
        ("other", [b"-p", b"/home/user/.config/quickshell/glyph/lock.qml"], False),
    ],
)
def test_lock_process_detection(tmp_path, monkeypatch, comm, args, expected):
    process = tmp_path / "123"
    process.mkdir()
    (process / "comm").write_text(comm + "\n")
    (process / "cmdline").write_bytes(b"\0".join([comm.encode(), *args, b""]))
    monkeypatch.setattr(voice, "Path", lambda _: tmp_path)

    read_bytes = Path.read_bytes
    with patch.object(Path, "read_bytes", autospec=True, side_effect=read_bytes) as read_args:
        assert voice.SessionLockCheck._lock_client_running() is expected
        if comm == "qs" or comm.startswith("quickshell"):
            read_args.assert_called_once_with(process / "cmdline")
        else:
            read_args.assert_not_called()


def test_lock_process_detection_ignores_other_users(tmp_path, monkeypatch):
    process = tmp_path / "123"
    process.mkdir()
    monkeypatch.setattr(voice, "Path", lambda _: tmp_path)
    monkeypatch.setattr(voice.os, "getuid", lambda: process.stat().st_uid + 1)

    with patch.object(Path, "read_text") as read_comm, patch.object(Path, "read_bytes") as read_args:
        assert not voice.SessionLockCheck._lock_client_running()
        read_comm.assert_not_called()
        read_args.assert_not_called()


def test_paused_remains_paused_after_lock_and_unlock(coordinator):
    c = coordinator
    c.pause()
    c.apply_lock(True)
    c.apply_lock(False)
    assert c.paused
    assert c.listener is None
    assert c.overlay.states[-1][0] == "paused"
    c.resume()
    assert not c.paused
    assert c.launched[-1][0] == "listener"


def test_does_not_dispatch_stale_or_untriggered_commands(coordinator):
    c = coordinator
    c.on_event("listener", object(), {"event": "command", "text": "Open Calculator"})
    c.on_event("listener", c.listener, {"event": "command", "text": "Open Calculator"})
    assert not c.launched


def test_dictated_content_never_appears_in_overlay(coordinator):
    c = coordinator
    content = "private dictated content"
    c.handle_command(f"Could you dictate: {content}")
    assert content in c.launched[-1][2]
    assert content not in str(c.overlay.states)
    c.on_event("action", c.action, {"event": "status", "text": content})
    c.on_event("action", c.action, {"event": "done", "text": content})
    assert content not in str(c.overlay.states)


def test_idle_clears_preview_and_status(coordinator):
    c = coordinator
    c.handle_command("Open Calculator")
    c.on_event("action", c.action, {"event": "done", "text": "Opened Calculator"})
    c.on_event("action", c.action, {"event": "exit"})
    c.clear_result()
    assert c.heard_command == ""
    assert c.last_status == ("working", "", "")
    assert c.overlay.states[-1][0] == "ready"


def test_typed_command_with_microphone_paused(coordinator):
    c = coordinator
    c.pause()
    c.submit("Open Calculator")
    assert c.action is not None
    assert c.listener is None
    assert c.overlay.mic_paused
    c.on_event("action", c.action, {"event": "done", "text": "Opened Calculator"})
    assert c.overlay.states[-1][0] == "done"
    c.on_event("action", c.action, {"event": "exit"})
    c.clear_result()
    assert c.overlay.states[-1][0] == "paused" and c.listener is None


def test_redirect_replaces_busy_action(coordinator, monkeypatch):
    c = coordinator
    canceled = []
    monkeypatch.setattr(voice, "terminate", lambda process, **kw: canceled.append((process, kw)))
    c.handle_command("First request")
    prior = c.action
    c.submit("Actually, second request")
    assert canceled[-1][0] is prior
    assert c.action is prior
    assert c.launched[-1][2] == "First request"
    c.on_event("action", prior, {"event": "exit"})
    assert c.launched[-1][2] == "Actually, second request"
    assert c.action is not prior
    c.on_event("action", prior, {"event": "done", "text": "Stale result"})
    assert "Stale result" not in str(c.overlay.states)


def test_pausing_microphone_does_not_cancel_current_action(coordinator):
    c = coordinator
    c.submit("First request")
    prior = c.action
    c.pause()
    assert c.action is prior
    assert c.listener is None
    assert c.overlay.mic_paused
    c.stop()
    assert c.action is prior and c.action_interrupted
    c.on_event("action", prior, {"event": "exit"})
    assert c.action is None and c.paused
