"""Clarify a missing spoken object before the broad desktop planner."""

from pathlib import Path

import pytest


@pytest.fixture
def action_module(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.delenv("FREEFALL_GLYPH_SHELL", raising=False)
    import action

    return action


@pytest.mark.parametrize(
    ("utterance", "needs_detail"),
    [
        ("Add for Pidgin Calculator.", True),
        ("add for pidgin calculator", True),
        ("Add in Calculator.", True),
        ("Move to my Calculator", True),
        ("Put in the text editor app.", True),
        ("Add four Pidgin Calculator.", True),
        ("Add 4 Pidgin Calculator.", True),
        ("Add four calculator.", True),
        ("Add four in Calculator.", True),
        ("Add four plus five", False),
        ("Add four plus five in Calculator", False),
        ("Press two then plus then three then equals", False),
        ("Type Add in Calculator", False),
        ("Where is Calculator?", False),
        ("Move to New York", False),
        ("Move to the next tab", False),
        ("Move the file to my Calculator", False),
        ("Open Calculator", False),
    ],
)
def test_only_missing_object_with_app_evidence_matches(action_module, utterance, needs_detail):
    assert action_module._needs_app_action_detail(utterance) is needs_detail


@pytest.mark.parametrize("utterance", ["Add for Pidgin Calculator.", "Add in Calculator.", "Move to my Calculator"])
def test_unclear_spoken_app_action_never_enters_the_planner(action_module, monkeypatch, utterance):
    events = []
    monkeypatch.setattr(action_module, "hosted", lambda *_args, **_kw: pytest.fail("Unexpected planner handoff"))
    action_module.dispatch(utterance, lambda *event: events.append(event), voice=True)
    assert events == [("error", "Say the full action, or say “Open” followed by the app name.")]


@pytest.mark.parametrize(
    "context",
    [
        {"screen_context": True},
        {"preferred": "spotify"},
        {"conversation": {"question": "What is granulation?", "answer": "It is a textured surface."}},
        {"correction_key": "a" * 64},
        {"previous_command": "open calculator"},
    ],
)
def test_inherited_context_does_not_route_an_incomplete_request(action_module, monkeypatch, context):
    events = []
    monkeypatch.setattr(action_module, "hosted", lambda *_args, **_kw: pytest.fail("Unexpected planner handoff"))
    action_module.dispatch("Add four calculator.", lambda *event: events.append(event), voice=True, **context)
    assert events == [("error", "Say the full action, or say “Open” followed by the app name.")]


def test_typed_keeps_legacy_route(action_module, monkeypatch):
    calls = []
    monkeypatch.setattr(action_module, "hosted", lambda text, *_args, **_kw: calls.append(text))
    action_module.dispatch("Add in Calculator.", lambda *_: None, voice=False)
    assert calls == ["Add in Calculator."]


def test_complete_arithmetic_keeps_its_contextual_route(action_module, monkeypatch):
    events = []
    monkeypatch.setattr(action_module, "hosted", lambda *_args, **_kw: pytest.fail("Unexpected planner handoff"))
    action_module.dispatch("Add four plus five", lambda *event: events.append(event), voice=True, screen_context=True)
    assert events == [("done", "4 + 5 = 9")]


@pytest.mark.parametrize(
    "utterance",
    ["Stop opening Calculator", "Please stop opening Calculator.", "Stop launching Spotify"],
)
def test_stop_opening_cannot_fall_through_to_any_launch(action_module, monkeypatch, utterance):
    events = []

    def unexpected(*_args, **_kwargs):
        pytest.fail("Cancellation entered an action route")

    monkeypatch.setattr(action_module, "hosted", unexpected)
    monkeypatch.setattr(action_module.local_actions, "perform", unexpected)
    monkeypatch.setattr(action_module, "_visible_app_launch", unexpected)
    action_module.dispatch(utterance, lambda *event: events.append(event), voice=True, screen_context=True)
    assert events == [("done", "No app launch was started.")]
