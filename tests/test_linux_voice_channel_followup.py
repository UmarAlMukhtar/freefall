"""A channel clarification grants only one same-session short reply opportunity."""

import io
from types import SimpleNamespace

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator
voice = fixtures.voice
QUESTION = "Which YouTube channel did you mean?"


@pytest.fixture
def clarification(coordinator, monkeypatch):
    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(voice, "spoken_memory_enabled", lambda: False)
    monkeypatch.setattr(
        voice,
        "channel_followup",
        lambda text: "Play the latest video from Linus Tech Tips on YouTube" if text == "Linus Tech Tips" else None,
    )
    return c


def ask(c, **event):
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "Play the latest video from that channel on YouTube"})
    c.action_event({"event": "error", "text": QUESTION, "clarify_channel": True, **event})
    c.action_event({"event": "exit"})


def reply(c, text):
    token = c.followup_token
    c.listener_event({"event": "wake", "token": token})
    c.listener_event({"event": "command", "token": token, "text": text})


def test_one_reply_resolves_original_goal(clarification):
    c = clarification
    ask(c)
    assert c.session_channel and c.followup_token
    assert c.overlay.states[-1] == ("listening", QUESTION, "")
    assert not c.heard_command
    reply(c, "Linus Tech Tips")
    assert c.launched[-1][2] == "Play the latest video from Linus Tech Tips on YouTube"
    assert not c.session_channel
    c.action_event({"event": "error", "text": QUESTION, "clarify_channel": True})
    assert not c.session_channel


@pytest.mark.parametrize("text", ["Open Firefox", "What time is it?", "Type Linus Tech Tips"])
def test_unrelated_reply_runs_normally_and_consumes_opportunity(clarification, text):
    c = clarification
    ask(c)
    reply(c, text)
    assert c.launched[-1][2] == text
    assert not c.session_channel


@pytest.mark.parametrize("method", ["cancel_followup", "pause", "stop", "typing_started"])
def test_interruptions_discard_channel_question(clarification, method):
    c = clarification
    ask(c)
    getattr(c, method)()
    assert not c.session_channel


def test_remote_transition_cannot_consume_channel_reply(clarification, monkeypatch):
    c = clarification
    ask(c)
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "remote")
    reply(c, "Linus Tech Tips")
    assert c.launched[-1][2] == "Linus Tech Tips"
    assert not c.session_channel


def test_malformed_or_untrusted_event_cannot_arm_channel(clarification):
    c = clarification
    c.handle_command("Play the latest video")
    c.action_event({"event": "error", "text": "Which channel?", "clarify_channel": True})
    assert not c.session_channel


def test_typed_request_cannot_arm_channel(clarification):
    c = clarification
    c.submit("Play the latest video")
    c.action_event({"event": "error", "text": QUESTION, "clarify_channel": True})
    assert not c.session_channel


def test_ack_and_expiration_clear_listening_question(clarification):
    c = clarification
    waves = []
    c.overlay.followup = waves.append
    ask(c)
    token = c.followup_token
    c.listener_event({"event": "armed", "token": token, "deadline": "bad"})
    assert not c.followup_confirmed
    c.listener_event({"event": "armed", "token": token, "deadline": c.followup_deadline})
    assert waves[-1] is True
    assert c.state == "listening"
    c.listener_event({"event": "expired", "token": token})
    assert not c.session_channel and not c.followup_token
    assert c.state == "ready" and waves[-1] is False
