"""Test reviewed browser closing without accessing the desktop."""

from dataclasses import replace
from pathlib import Path
import time

import pytest


@pytest.fixture
def voice(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.delenv("FREEFALL_VOICE_STOP_ID", raising=False)
    import action
    import desktop_turn
    import freefall_voice
    import gesture_review
    import gestures

    return action, desktop_turn, freefall_voice, gesture_review, gestures


@pytest.mark.parametrize(
    ("command", "shortcut"),
    [
        ("in the browser close all the tabs", "close window"),
        ("In the browser, close all the tabs.", "close window"),
        ("Close all tabs in this window.", "close window"),
        ("Close this tab, please.", "ctrl+w"),
        ("Close the active browser tab", "ctrl+w"),
    ],
)
def test_browser_close_grammar(voice, command, shortcut):
    _, desktop_turn, _, gesture_review, gestures = voice
    assert desktop_turn.browser_close_shortcut(command) == shortcut
    assert gestures.navigation_key("press " + shortcut) is None
    assert gesture_review._heading(gestures.Gesture("key", (0, 0), shortcut=shortcut)) == (
        "Close browser window" if shortcut == "close window" else "Close active browser tab"
    )


@pytest.mark.parametrize(
    "command",
    [
        "Don't close all the tabs.",
        "Close all tabs and reopen the browser",
        "Close all tabs except the first",
        "Close all tabs in every window",
        "If I am away, close all tabs",
        "Tell me what “close all tabs” does",
    ],
)
def test_ambiguous_closing_is_never_dispatched(voice, monkeypatch, command):
    action, desktop_turn, _, _, _ = voice
    monkeypatch.setattr(desktop_turn, "_run_browser_close", lambda *_: pytest.fail("Unexpected close"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected hosted action"))
    events = []
    action.dispatch(command, lambda *event, **_: events.append(event))
    assert any(event[0] == "error" for event in events)


@pytest.mark.parametrize("case", ["close", "single", "cancel", "changed", "non-browser", "prompt", "locked"])
def test_browser_close_review_and_dispatch(voice, monkeypatch, case):
    action, _, freefall_voice, gesture_review, gestures = voice
    target = gestures.Target(
        123,
        "0x100",
        "org.gnome.Nautilus" if case == "non-browser" else "brave-browser",
        "Synthetic tab",
        1,
        (0, 0, 900, 600),
        1,
        "test",
        (0, 0, 900, 600),
        1.0,
        0,
        (300, 300),
        time.monotonic(),
        "test",
    )
    foreground = [target]
    sent = []
    review_descriptions = []
    tickets = []
    events = []

    def capture(**_):
        return replace(foreground[0], observed_at=time.monotonic())

    def review(expected, _gesture, *, description, cancelled, timeout):
        assert expected.same_view(target)
        assert not cancelled()
        assert timeout == 15
        review_descriptions.append(description)
        if case == "changed":
            foreground[0] = replace(target, title="Another tab")
        return case != "cancel"

    class TestGate(action.InputGate):
        def __call__(self, event, _text):
            tickets.append(event)

    monkeypatch.setattr(freefall_voice, "SessionLockCheck", lambda: lambda **_: case == "locked")
    monkeypatch.setattr(gestures.preferences, "load", lambda: {"reviewed_gestures": True})
    monkeypatch.setattr(gestures, "capture_target", capture)
    monkeypatch.setattr(gesture_review, "review", review)
    monkeypatch.setattr(gestures, "_send_navigation_key", lambda ready, key: sent.append((ready.address, key)))
    monkeypatch.setattr(gestures, "_read", lambda _: [] if case == "close" else [{"address": target.address}])
    command = "Close this tab" if case == "single" else "In the browser close all the tabs"
    action.dispatch(
        command, lambda *event, **_: events.append(event), voice=True, control=TestGate(None, None, enabled=True)
    )
    reviewed = case not in {"non-browser", "locked"}
    assert tickets == (["input_begin", "input_end"] if reviewed else [])
    assert len(review_descriptions) == int(reviewed)
    if reviewed:
        assert review_descriptions[0] == (
            "Close active tab in this window" if case == "single" else "Close all tabs in this window"
        )
    if case in {"close", "single", "prompt"}:
        assert sent == [(target.address, "ctrl+w" if case == "single" else "close window")]
        assert events[-1][0] == "done"
        if case == "prompt":
            assert events[-1][1] == "Sent the close request. Check the browser for a confirmation prompt."
    else:
        assert not sent
        assert events[-1][0] == "error"


def test_compositor_close_uses_exact_address(voice, monkeypatch):
    from types import SimpleNamespace

    _, _, _, _, gestures = voice
    commands = []

    def dispatch(argv, **kwargs):
        commands.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b"ok")

    monkeypatch.setattr(gestures.subprocess, "run", dispatch)
    window = SimpleNamespace(address="0x100", app="brave-browser")
    gestures._send_navigation_key(window, gestures.BROWSER_CLOSE_WINDOW)
    assert commands[0][0] == [
        gestures.HYPRCTL,
        "dispatch",
        'hl.dsp.window.close({ window = "address:0x100" })',
    ]
    with pytest.raises(ValueError):
        gestures._send_navigation_key(SimpleNamespace(address="0x100", app="foot"), gestures.BROWSER_CLOSE_WINDOW)
    assert len(commands) == 1


@pytest.mark.parametrize(
    ("reviewed", "countdown", "kind", "shortcut", "enabled"),
    [
        (True, True, "key", "close window", True),
        (True, True, "key", "ctrl+w", True),
        (True, True, "key", "f11", True),
        (True, True, "key", "enter", False),
        (True, True, "move", "", True),
        (True, True, "scroll", "", True),
        (True, True, "click", "", False),
        (True, True, "drag", "", False),
        (True, True, "hold", "", False),
        (True, False, "key", "close window", False),
        (False, True, "key", "close window", False),
        (True, "true", "key", "close window", False),
    ],
)
def test_countdown_requires_both_preferences_and_safe_intent(
    voice, monkeypatch, reviewed, countdown, kind, shortcut, enabled
):
    _, desktop_turn, _, _, gestures = voice
    monkeypatch.setattr(
        gestures.preferences, "load", lambda: {"reviewed_gestures": reviewed, "action_countdown": countdown}
    )
    options = desktop_turn._countdown_review(gestures.Gesture(kind, (0, 0), shortcut=shortcut))
    assert bool(options) is enabled
    if enabled:
        monkeypatch.setattr(
            gestures.preferences, "load", lambda: {"reviewed_gestures": reviewed, "action_countdown": False}
        )
        assert options["countdown_allowed"]() is False


@pytest.mark.parametrize(
    ("previous", "now", "expected"),
    [
        ((14.75, 114.75), (15.00, 115.00), 5.0),
        ((14.75, 114.75), (14.99, 114.99), 4.99),
        ((14.75, 114.75), (17.00, 117.00), None),
        ((14.75, 114.75), (15.00, 116.00), None),
        ((14.75, 114.75), (14.70, 114.70), None),
        ((14.75, 114.99), (15.00, 115.26), None),
    ],
)
def test_countdown_clock_rejects_pause_or_suspend(voice, previous, now, expected):
    _, _, _, gesture_review, _ = voice
    elapsed = gesture_review._countdown_elapsed((10, 110), previous, now)
    if expected is None:
        assert elapsed is None
    else:
        assert elapsed == pytest.approx(expected)
