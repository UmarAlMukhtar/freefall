"""Calibrating suspends command recognition until the worker exits."""

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator
voice = fixtures.voice


@pytest.mark.parametrize("typed", [False, True])
def test_calibration_lifecycle(coordinator, typed):
    c = coordinator
    old_listener = c.listener
    c.handle_command("calibrate my voice", typed=typed)
    assert c.calibrating
    assert c.listener is None
    assert not c.listener_ready
    assert c.launched[-1] == (
        "action",
        [str(c.root / "venv/bin/python"), "-I", "-u", str(voice.VOICE_DIR / "accent.py")],
        None,
    )
    action = c.action
    c.on_event("action", action, {"event": "status", "text": "Read the phrase"})
    assert c.overlay.states[-1][1] == "Read the phrase"
    c.on_event("listener", old_listener, {"event": "wake"})
    c.on_event("listener", old_listener, {"event": "command", "text": "Open Firefox"})
    c.start_listener()
    assert c.listener is None
    c.on_event("action", action, {"event": "done", "text": "Calibration completed"})
    assert c.overlay.states[-1][1] == "Calibration completed"
    assert c.followup_token is None
    assert c.calibrating and c.listener is None
    c.on_event("action", action, {"event": "exit"})
    assert not c.calibrating
    assert c.listener is not None
    c.listener_event({"event": "ready"})
    assert c.overlay.states[-1][1] == "Calibration completed"


@pytest.mark.parametrize("interrupt", ["stop", "pause", "lock", "device"])
def test_calibration_interrupts(coordinator, interrupt):
    c = coordinator
    c.microphone = ("original", False, True)
    c.handle_command("learn my voice", typed=True)
    assert c.calibrating
    old_action = c.action
    if interrupt == "stop":
        c.stop()
        assert c.listener is not None
    elif interrupt == "pause":
        c.pause()
        assert c.listener is None
    elif interrupt == "lock":
        c.apply_lock(True)
        assert c.listener is None
    else:
        c.apply_device(("new", False, True))
        assert c.listener is not None
    assert not c.calibrating
    assert c.action is None
    assert c.followup_token is None
    c.on_event("action", old_action, {"event": "done", "text": "Calibration completed"})
    assert c.followup_token is None


def test_calibration_blocked_while_paused(coordinator):
    c = coordinator
    c.pause()
    c.handle_command("learn my voice", typed=True)
    assert not c.calibrating
    assert c.action is None


@pytest.mark.parametrize(
    "phrase",
    [
        "learn my voice",
        "learn my accent",
        "learn how I speak",
        "calibrate my voice",
        "calibrate my accent",
        "calibrate my speech",
        "Please, learn my accent",
    ],
)
def test_calibration_control_phrases(phrase):
    assert voice.control_command(phrase) == "calibrate"


@pytest.mark.parametrize(
    "phrase",
    ["Type learn my accent", "Dictate calibrate my speech", "How can I learn my accent?", "Open voice settings"],
)
def test_unrelated_phrases_are_not_calibration_controls(phrase):
    assert voice.control_command(phrase) is None
