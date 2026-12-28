"""Local conversational memory stays inside the currently armed voice session."""

import io
from types import SimpleNamespace

import pytest
import test_voice_coordinator as fixtures


@pytest.fixture(autouse=True)
def local_backend(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")


coordinator = fixtures.coordinator


def complete(c, *, metadata=None):
    c.listener = SimpleNamespace(stdin=io.StringIO())
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "What is a nebula?"})
    c.action_event({"event": "done", "text": "A cloud of dust and gas.", **(metadata or {})})
    c.action_event({"event": "exit"})
    return {"question": "What is a nebula?", "answer": "A cloud of dust and gas."}


def test_only_local_chat_attaches_previous_turn_to_spoken_followup(coordinator):
    c = coordinator
    turn = complete(c, metadata={"local_chat": True})
    assert c.session_conversation == turn

    captured = []
    launch = c.launch

    def capture(kind, argv, request=None):
        captured.append(dict(c.request_metadata))
        return launch(kind, argv, request)

    c.launch = capture
    c.listener_event({"event": "wake", "token": c.followup_token})
    c.listener_event({"event": "command", "token": c.followup_token, "text": "Tell me more"})
    assert captured[-1]["conversation"] == turn
    assert c.session_conversation is None


@pytest.mark.parametrize("metadata", [{}, {"local_chat": True, "screen_context": True}])
def test_other_results_never_store_conversation(coordinator, metadata):
    complete(coordinator, metadata=metadata)
    assert coordinator.session_conversation is None


@pytest.mark.parametrize("boundary", ["typing_started", "cancel_followup", "pause", "stop"])
def test_conversation_erased_at_session_boundary(coordinator, boundary):
    complete(coordinator, metadata={"local_chat": True})
    assert coordinator.session_conversation
    getattr(coordinator, boundary)()
    assert coordinator.session_conversation is None


def test_typed_request_carries_no_previous_turn(coordinator):
    c = coordinator
    complete(c, metadata={"local_chat": True})
    launch = c.launch
    captured = []

    def capture(kind, argv, request=None):
        captured.append(dict(c.request_metadata))
        return launch(kind, argv, request)

    c.launch = capture
    c.submit("Tell me more")
    assert "conversation" not in captured[-1]
    assert c.session_conversation is None
