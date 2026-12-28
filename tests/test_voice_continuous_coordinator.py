"""Persistent follow-up coordinator checks without GTK or microphone access."""

import importlib.util
import io
from pathlib import Path
from types import SimpleNamespace

import pytest


VOICE_FILE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/freefall_voice.py"
SPEC = importlib.util.spec_from_file_location("continuous_coordinator", VOICE_FILE)
voice = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(voice)


class Overlay:
    def __init__(self, *_):
        self.window = self
        self.waves = []
        self.states = []

    def followup(self, active):
        self.waves.append(active)

    def show(self, state, text, detail, **kwargs):
        self.states.append((state, text, detail))

    def hide(self):
        pass


@pytest.fixture
def session(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.preferences, "load", lambda: {"followup_seconds": 15, "continuous_followup": True})
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    glib = SimpleNamespace(timeout_add=lambda *_: 1, source_remove=lambda *_: None)
    coordinator = voice.Coordinator(glib, Overlay, Path("/fake/root"), lock_check=lambda: False)
    coordinator.listener = SimpleNamespace(stdin=io.StringIO())
    coordinator.listener_ready = True
    return coordinator, clock


def ack(coordinator, token=1):
    coordinator.listener_event({"event": "armed", "token": token, "continuous": True})


def test_open_session_discards_old_context_but_accepts_a_fresh_command(session, monkeypatch):
    c, clock = session
    received = []
    monkeypatch.setattr(c, "handle_command", lambda text, **_: received.append(text))
    c.session_player = "org.mpris.MediaPlayer2.example"
    c.session_previous_command = "private text from an older request"
    c.session_channel = True
    c.spoken_result("done", "Previous result", eligible=True)
    assert c.listener.stdin.getvalue() == "arm_open 1\n"
    ack(c)
    assert c.overlay.waves[-1]
    clock[0] += 600
    c.check_followup(clock[0])
    assert c.followup_token == 1 and c.followup_confirmed
    assert c.session_player is None and not c.session_previous_command and not c.session_channel
    assert c.overlay.states[-1] == ("listening", "", "")
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "text": "Open Files", "token": 1})
    assert received == ["Open Files"]


def test_wake_only_arms_continuous_and_repeated_name_rearms_same_token(session):
    c, _ = session
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.listener_event({"event": "empty", "reason": "wake_only"})
    assert c.listener.stdin.getvalue() == "arm_open 1\n"
    ack(c)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "thinking", "token": 1})
    ack(c)
    assert not c.intent_active and c.followup_token == 1 and c.followup_confirmed
    assert c.overlay.waves[-1]


def test_unconfirmed_wake_does_not_arm_open_session(session):
    c, _ = session
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.listener_event({"event": "empty", "reason": "wake_unconfirmed"})
    assert not c.followup_confirmed and c.followup_token is None
    assert c.listener.stdin.getvalue() == ""
    assert c.overlay.states[-1][0] == "ready"


@pytest.mark.parametrize("reason", ["unintelligible", "incomplete_request", "too_long"])
def test_open_conversation_recovers_after_a_bad_turn(session, reason):
    c, _ = session
    assert c.arm_followup()
    ack(c)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "thinking", "token": 1})
    c.listener_event({"event": "empty", "reason": reason, "token": 1})
    assert c.followup_token == 2 and not c.followup_confirmed
    assert c.listener.stdin.getvalue() == "arm_open 1\ncancel\narm_open 2\n"
    ack(c, token=2)
    assert c.followup_confirmed and c.overlay.waves[-1]


def test_open_conversation_rejects_old_or_unacknowledged_events(session, monkeypatch):
    c, clock = session
    received = []
    monkeypatch.setattr(c, "handle_command", lambda text, **_: received.append(text))
    assert c.arm_followup()
    ack(c, token=99)
    c.listener_event({"event": "armed", "token": 1, "deadline": 114.0})
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "Open Files"})
    c.listener_event({"event": "empty", "reason": "unintelligible", "token": 1})
    assert not c.intent_active and not received and c.followup_token == 1
    clock[0] += 4
    ack(c)
    assert not c.followup_confirmed
    c.check_followup(clock[0])
    assert c.followup_token is None


def test_push_to_talk_has_a_finite_window(session):
    c, _ = session
    c.talk()
    assert c.listener.stdin.getvalue() == "arm 1 115.000000\n"
    assert not c.followup_open


def start_action(c, monkeypatch, command="Open Files"):
    launched = []
    terminated = []

    def launch(kind, argv, request):
        assert kind == "action"
        launched.append(request)
        c.action = object()

    monkeypatch.setattr(c, "launch", launch)
    monkeypatch.setattr(c, "refresh_stop_monitor", lambda **_: None)
    monkeypatch.setattr(voice, "terminate", lambda process: terminated.append(process))
    c.handle_command(command)
    return launched, terminated


@pytest.mark.parametrize("phrase", ["bye", "rest"])
def test_sleep_while_action_is_running_stops_it_and_discards_late_result(session, monkeypatch, phrase):
    c, _ = session
    launched, terminated = start_action(c, monkeypatch)
    action = c.action
    assert c.listener.stdin.getvalue() == "arm_open 1\n"
    ack(c)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": phrase})
    assert terminated == [action] and launched == ["Open Files"]
    assert c.followup_token is None and not c.paused
    c.action_event({"event": "done", "text": "Previous action completed"})
    c.action_event({"event": "exit"})
    assert c.followup_token is None
    assert c.listener.stdin.getvalue() == "arm_open 1\n"


def test_request_while_working_queues_and_does_not_overlap(session, monkeypatch):
    c, _ = session
    launched, terminated = start_action(c, monkeypatch)
    ack(c)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "Open Firefox"})
    assert launched == ["Open Files"] and not terminated
    assert c.tasks.queued[0].text == "Open Firefox" and not c.tasks.queued[0].followup
    assert c.listener.stdin.getvalue() == "arm_open 1\narm_open 2\n"
    ack(c, token=2)
    c.action_event({"event": "done", "text": "Files opened"})
    assert c.followup_token == 2 and launched == ["Open Files"]
    c.action_event({"event": "exit"})
    assert launched == ["Open Files", "Open Firefox"]


@pytest.mark.parametrize("ack_before_result", [True, False])
def test_finish_reuses_working_token_and_refreshes_context(session, monkeypatch, ack_before_result):
    c, clock = session
    start_action(c, monkeypatch, "Play music on Spotify")
    if ack_before_result:
        ack(c)
    clock[0] += 1
    c.action_event({"event": "done", "text": "Playing", "player": "spotify"})
    assert c.followup_token == 1 and c.followup_deadline == 116.0
    assert c.session_player == "spotify"
    assert c.listener.stdin.getvalue() == "arm_open 1\n"
    if not ack_before_result:
        ack(c)
    assert c.followup_confirmed and c.overlay.waves[-1]


def test_bad_turn_while_working_gets_one_new_token(session, monkeypatch):
    c, _ = session
    start_action(c, monkeypatch)
    ack(c)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "empty", "token": 1, "reason": "too_long"})
    assert c.followup_token == 2 and c.state == "working"
    assert c.listener.stdin.getvalue() == "arm_open 1\ncancel\narm_open 2\n"


def test_opt_out_closes_live_followup_without_restarting(session, monkeypatch):
    c, clock = session
    start_action(c, monkeypatch)
    ack(c)
    monkeypatch.setattr(voice.preferences, "load", lambda: {"followup_seconds": 15})
    clock[0] += 3
    c.check_followup(clock[0])
    assert c.followup_token is None and not c.action_can_follow
    c.action_event({"event": "done", "text": "Completed"})
    assert c.listener.stdin.getvalue() == "arm_open 1\ncancel\n"


@pytest.mark.parametrize("phrase", ["Bye", "rest", "Good bye, please.", "Hey Freefall, take a rest."])
def test_exact_sleep_control(phrase):
    assert voice.control_command(phrase) == "sleep"
    assert voice.control_command("type " + phrase) is None
    assert voice.control_command("read the rest of the page") is None
