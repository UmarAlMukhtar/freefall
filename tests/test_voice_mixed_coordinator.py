"""Tests for ephemeral speech-to-keyboard follow-up context."""

import io
from types import SimpleNamespace

import pytest
import test_voice_coordinator as fixtures


coordinator = fixtures.coordinator
voice = fixtures.voice


@pytest.fixture
def bridge(coordinator, monkeypatch):
    c = coordinator
    clock = [100.0]
    settings = {"followup_seconds": 15, "continuous_followup": True}
    sent = []
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(voice.preferences, "load", lambda: settings.copy())
    monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: False)
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    c.listener = SimpleNamespace(stdin=io.StringIO())
    launch = c.launch

    def send(kind, argv, request=None):
        if kind == "action":
            sent.append((request, dict(c.request_metadata)))
        return launch(kind, argv, request)

    monkeypatch.setattr(c, "launch", send)
    return c, clock, settings, sent


def settle(c, result, *, acknowledge=True, text="Why does the Moon have phases?", speaker=None):
    c.listener_event({"event": "wake"})
    command = {"event": "command", "text": text}
    if speaker is not None:
        command["speaker"] = speaker
    c.listener_event(command)
    if c.action is not None:
        child = c.action
        c.on_event("action", child, {"event": "done", "text": "Previous answer", **result})
        c.on_event("action", child, {"event": "exit"})
    if acknowledge and c.followup_token is not None:
        c.listener_event({"event": "armed", "token": c.followup_token, "continuous": True})


@pytest.mark.parametrize(
    "result,question,expected",
    [
        ({"player": "spotify"}, "Pause it", {"preferred": "spotify"}),
        ({"screen_context": True}, "Which button?", {"screen_context": True}),
        (
            {"local_chat": True},
            "Explain that in more detail",
            {"conversation": {"question": "Why does the Moon have phases?", "answer": "Previous answer"}},
        ),
    ],
)
def test_acknowledged_speech_context_bridges_one_typed_turn(bridge, result, question, expected):
    c, _, _, sent = bridge
    settle(c, result)
    assert c.followup_confirmed
    c.typing_started()
    assert c.followup_token is None
    c.submit(question)
    assert sent[-1] == (question, {"typed_continuation": True, **expected})
    assert not c.action_can_follow and c.typed_followup is None
    child = c.action
    c.on_event("action", child, {"event": "done", "text": "Typed answer", "player": "spotify"})
    c.on_event("action", child, {"event": "exit"})
    assert c.followup_token is None
    c.typing_started()
    c.submit("Resume it")
    assert sent[-1][1] == {"personal": True}


@pytest.mark.parametrize(
    "boundary",
    [
        "missing acknowledgement",
        "direct submit",
        "before composer",
        "during composer",
        "cancel",
        "minimize",
        "signal lost",
        "lock",
        "mode changed",
        "backend changed",
        "guest",
        "private source",
        "private target",
        "held",
        "personal conversation",
    ],
)
def test_no_handoff_across_privacy_or_lifetime_boundaries(bridge, monkeypatch, boundary):
    c, clock, settings, sent = bridge
    question = "Tell me more" if boundary == "personal conversation" else "Pause it"
    result = {"local_chat": True} if boundary == "personal conversation" else {"player": "spotify"}
    if boundary == "personal conversation":
        monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: True)
    settle(
        c,
        result,
        acknowledge=boundary != "missing acknowledgement",
        text="Type hidden text" if boundary == "private source" else "Why does the Moon have phases?",
        speaker="guest" if boundary == "guest" else None,
    )
    if boundary == "before composer":
        clock[0] += 18
        c.check_followup(clock[0])
    if boundary == "held":
        c.session_control("pause")
    if boundary != "direct submit":
        c.typing_started()
    if boundary == "during composer":
        clock[0] += 18
        c.check_followup(clock[0])
    if boundary == "cancel":
        c.overlay.on_typing_cancel()
        c.typing_started()
    if boundary == "minimize":
        c.overlay.on_minimize()
    if boundary == "signal lost":
        c.listener_event({"event": "signal_lost"})
    if boundary == "lock":
        monkeypatch.setattr(c, "start_listener", lambda: None)
        c.apply_lock(True)
        c.apply_lock(False)
    if boundary == "mode changed":
        settings["continuous_followup"] = False
    if boundary == "backend changed":
        monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "chatgpt")
    if boundary == "private target":
        question = "Type private words"
    before = len(sent)
    c.submit(question)
    if boundary == "held":
        assert len(sent) == before and c.tasks.paused
    else:
        assert len(sent) == before + 1
        assert sent[-1][1].keys().isdisjoint({"typed_continuation", "preferred", "screen_context", "conversation"})
    assert c.typed_followup is None


def test_only_allowlisted_context_crosses_keyboard_boundary(bridge):
    c, _, _, sent = bridge
    settle(c, {"player": "spotify"})
    c.session_previous_command = "old explicit request"
    c.session_correction_key = "1" * 64
    c.session_conversation = {"question": "Old question", "answer": "Old answer"}
    c.session_app = True
    c.session_channel = True
    c.typing_started()
    c.submit("Pause it")
    assert sent[-1] == ("Pause it", {"typed_continuation": True, "preferred": "spotify"})
