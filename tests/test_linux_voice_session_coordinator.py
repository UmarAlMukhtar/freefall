"""Deterministic tests of coordinator/listener follow-up control."""

import io
import json
from types import SimpleNamespace

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator
voice = fixtures.voice


def begin(coordinator, monkeypatch, text="Open Calculator", **result_metadata):
    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": text})
    c.action_event({"event": "done", "text": "Completed", **result_metadata})
    c.action_event({"event": "exit"})
    return c


def test_arms_and_continues_after_spoken_result(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    assert c.listener.stdin.getvalue() == "arm 1 115.000000\n"
    assert c.result_timer is None
    c.listener_event({"event": "armed", "token": 1, "deadline": 115.0})
    c.listener_event({"event": "wake", "token": 1})
    assert c.followup_deadline is None
    c.listener_event({"event": "expired", "token": 1})
    assert c.intent_active
    c.listener_event({"event": "command", "token": 1, "text": "Open Firefox"})
    assert c.launched[-1][2] == "Open Firefox"
    c.action_event({"event": "error", "text": "Could not open"})
    assert c.listener.stdin.getvalue().endswith("arm 2 115.000000\n")


def test_expiry_returns_to_standby_and_stale_tokens_are_ignored(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    c.listener_event({"event": "expired", "token": 1})
    assert c.state == "ready"
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "Open Firefox"})
    assert c.launched[-1][2] == "Open Calculator"


def test_stop_disarms_and_sleep_keeps_microphone_ready(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "go to sleep"})
    assert not c.paused
    assert c.listener_ready
    assert c.followup_token is None


def test_typing_and_signal_loss_prevent_rearm(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    c.submit("Open Firefox")
    assert c.listener.stdin.getvalue().endswith("cancel\n")
    c.action_event({"event": "done", "text": "Completed"})
    assert c.followup_token is None
    c.action_event({"event": "exit"})
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "Open Calculator"})
    c.listener_event({"event": "signal_lost"})
    c.action_event({"event": "done", "text": "Completed"})
    assert c.followup_token is None


@pytest.mark.parametrize("method", ["on_typing", "on_minimize"])
def test_opening_keyboard_or_minimizing_disarms(coordinator, monkeypatch, method):
    c = begin(coordinator, monkeypatch)
    getattr(c.overlay, method)()
    assert c.followup_token is None
    assert c.listener.stdin.getvalue().endswith("cancel\n")
    assert c.state == "ready"


@pytest.mark.parametrize("interrupt", ["pause", "lock", "microphone"])
def test_interrupts_close_followup(coordinator, monkeypatch, interrupt):
    c = begin(coordinator, monkeypatch)
    stream = c.listener.stdin
    if interrupt == "pause":
        c.pause()
    elif interrupt == "lock":
        c.apply_lock(True)
    else:
        c.apply_device(("missing", False, False))
    assert c.followup_token is None
    assert stream.getvalue().endswith("cancel\n")


def test_control_handshake_times_out(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    c.check_followup(103.0)
    assert c.followup_token is None
    assert c.state == "ready"


def test_missing_expiry_event_recovers_after_grace_period(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    c.listener_event({"event": "armed", "token": 1, "deadline": 115.0})
    c.check_followup(119.0)
    assert c.followup_token is None
    assert c.state == "ready"


def capture_action_request(c, monkeypatch):
    class Pipe(io.StringIO):
        def close(self):
            pass

    request = Pipe()
    c.popen = lambda *args, **kwargs: SimpleNamespace(stdin=request)
    c.launch = voice.Coordinator.launch.__get__(c)
    monkeypatch.setattr(voice.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    return request


@pytest.mark.parametrize("phrase", ["pause", "play", "skip", "next", "previous", "Now, pause it."])
def test_spoken_followup_carries_concrete_player(coordinator, monkeypatch, phrase):
    c = begin(coordinator, monkeypatch, "Play jazz on Spotify", player="spotify")
    request = capture_action_request(c, monkeypatch)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": phrase})
    assert json.loads(request.getvalue()) == {"text": phrase, "voice": True, "preferred": "spotify"}


def test_screen_followup_preserves_exact_request(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch, "What's on my screen?", screen_context=True)
    request = capture_action_request(c, monkeypatch)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "Which button?"})
    assert json.loads(request.getvalue()) == {"text": "Which button?", "voice": True, "screen_context": True}


@pytest.mark.parametrize(
    "player", ["-spoof", ".spoof", "_spoof", "bad/name", "playerctld", "org.mpris.MediaPlayer2.playerctld", 123]
)
def test_invalid_player_metadata_not_forwarded(coordinator, monkeypatch, player):
    c = begin(coordinator, monkeypatch, player=player)
    request = capture_action_request(c, monkeypatch)
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": "pause it"})
    assert json.loads(request.getvalue()) == {"text": "pause it", "voice": True}


@pytest.mark.parametrize("method", ["wake", "typed", "expiry"])
def test_context_clears_at_session_boundary(coordinator, monkeypatch, method):
    c = begin(coordinator, monkeypatch, player="spotify", screen_context=True)
    request = capture_action_request(c, monkeypatch)
    if method == "expiry":
        c.listener_event({"event": "expired", "token": 1})
    if method == "typed":
        c.submit("pause it")
    else:
        c.listener_event({"event": "wake"})
        c.listener_event({"event": "command", "text": "pause it"})
    expected = {"text": "pause it"}
    if method != "typed":
        expected["voice"] = True
    assert json.loads(request.getvalue()) == expected


@pytest.mark.parametrize(
    "phrase,control",
    [
        ("Now, stop listening.", "pause"),
        ("Okay, now stop listening.", "pause"),
        ("All right, will you go to sleep.", "sleep"),
        ("Now, go to sleep.", "sleep"),
    ],
)
def test_prefixed_controls(phrase, control):
    assert voice.control_command(phrase) == control


@pytest.mark.parametrize(
    "phrase",
    [
        "Now, please type private text",
        "Okay, now type private text",
        "Alright, will you dictate private text",
        "Well, so insert text private text",
    ],
)
def test_prefixed_dictation_is_private(coordinator, phrase):
    coordinator.handle_command(phrase)
    assert coordinator.dictating
    assert coordinator.heard_command == ""
    assert "private text" not in str(coordinator.overlay.states)


def test_armed_wave_keeps_result_until_speech_starts(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    waves = []
    levels = []
    c.overlay.followup = waves.append
    c.overlay.level = levels.append

    c.listener_event({"event": "armed", "token": 1, "deadline": 115.0})
    c.listener_event({"event": "level", "token": 1, "value": 0.42})
    c.listener_event({"event": "level", "token": 2, "value": 0.84})
    c.check_followup(105.0)
    assert waves == [True]
    assert levels == [0.42]
    assert c.overlay.states[-1] == ("done", "Completed", "You said “Open Calculator”")

    c.listener_event({"event": "wake", "token": 1})
    assert waves == [True, False]
    assert c.overlay.states[-1][0] == "listening"
