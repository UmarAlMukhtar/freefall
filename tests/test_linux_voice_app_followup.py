"""App correction references stay within the next spoken follow-up."""

import io
import json
from types import SimpleNamespace

import pytest
import test_linux_voice_session_coordinator as session

coordinator = session.coordinator
voice = session.voice
KEY = "a1" * 32


def begin(coordinator, monkeypatch, *, event="error", key=KEY, typed=False, text="Open unknown app"):
    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    c.handle_command(text, typed=typed)
    child = c.action
    c.on_event("action", child, {"event": event, "text": "Could not open", "unknown_app_key": key})
    c.on_event("action", child, {"event": "exit"})
    return c


def followup(c, text):
    c.listener_event({"event": "armed", "token": 1, "deadline": 115.0})
    c.listener_event({"event": "wake", "token": 1})
    c.listener_event({"event": "command", "token": 1, "text": text})


def test_forwards_key_to_one_spoken_followup(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch)
    assert c.session_correction_key == KEY
    request = session.capture_action_request(c, monkeypatch)
    phrase = "I meant Firefox"
    followup(c, phrase)
    assert json.loads(request.getvalue()) == {"text": phrase, "voice": True, "correction_key": KEY}
    assert c.session_correction_key is None
    assert c.request_metadata == {}
    c.action_event({"event": "error", "text": "Failed"})
    assert c.session_correction_key is None


@pytest.mark.parametrize("key", [None, 12, {}, "a" * 63, "A" * 64, "g" * 64])
def test_rejects_invalid_key(coordinator, monkeypatch, key):
    c = begin(coordinator, monkeypatch, key=key)
    assert c.session_correction_key is None


@pytest.mark.parametrize("options", [{"event": "done"}, {"typed": True}, {"text": "Dictate private text"}])
def test_ignores_key_from_other_results(coordinator, monkeypatch, options):
    c = begin(coordinator, monkeypatch, **options)
    assert c.session_correction_key is None


@pytest.mark.parametrize("boundary", ["wake", "typed", "expiry", "pause", "lock", "error", "timeout"])
def test_clears_key_at_session_boundary(coordinator, monkeypatch, boundary):
    c = begin(coordinator, monkeypatch)
    if boundary == "wake":
        c.listener_event({"event": "wake"})
    elif boundary == "typed":
        c.submit("I meant Firefox")
    elif boundary == "expiry":
        c.listener_event({"event": "expired", "token": 1})
    elif boundary == "pause":
        c.pause()
    elif boundary == "lock":
        c.apply_lock(True)
    elif boundary == "error":
        c.listener_event({"event": "error"})
    else:
        c.check_followup(103.0)
    assert c.session_correction_key is None


@pytest.mark.parametrize(
    "phrase",
    [
        "Dictate private text",
        "I want you to type this private text",
        "Actually, dictate private text",
        "Okay, actually, I want you to type this private text",
        "I want you to actually insert text private text",
    ],
)
def test_dictation_followup_does_not_carry_key(coordinator, monkeypatch, phrase):
    c = begin(coordinator, monkeypatch)
    request = session.capture_action_request(c, monkeypatch)
    followup(c, phrase)
    assert json.loads(request.getvalue()) == {"text": phrase, "voice": True}
    assert c.session_correction_key is None
    assert c.dictating
    assert c.heard_command == ""
    c.action_event({"event": "done", "text": "private text"})
    assert "private text" not in str(c.overlay.states)


def test_stale_action_cannot_create_context(coordinator, monkeypatch):
    c = coordinator
    c.handle_command("Open unknown app")
    old_action = c.action
    c.handle_command("Actually open Firefox")
    c.on_event("action", old_action, {"event": "error", "unknown_app_key": KEY})
    assert c.session_correction_key is None
    c.on_event("action", old_action, {"event": "exit"})
    assert c.launched[-1][2] == "Actually open Firefox"
    assert c.session_correction_key is None


@pytest.mark.parametrize("result", ["done", "error"])
def test_explicit_correction_carries_prior_eligible_command(coordinator, monkeypatch, result):
    c = begin(coordinator, monkeypatch, event=result, key=None, text="Set Volume To Fifty")
    assert c.session_previous_command == "set volume to fifty"
    request = session.capture_action_request(c, monkeypatch)
    phrase = "No, I meant set volume to sixty"
    followup(c, phrase)
    assert json.loads(request.getvalue()) == {
        "text": phrase,
        "voice": True,
        "previous_command": "set volume to fifty",
    }
    assert c.session_previous_command == ""
    assert c.request_metadata == {}


@pytest.mark.parametrize("boundary", ["ordinary", "expiry", "typed", "fresh", "lock"])
def test_previous_command_clears_at_boundary(coordinator, monkeypatch, boundary):
    c = begin(coordinator, monkeypatch, key=None, text="Set volume to fifty")
    assert c.session_previous_command == "set volume to fifty"
    if boundary == "lock":
        c.apply_lock(True)
    else:
        request = session.capture_action_request(c, monkeypatch)
        phrase = "No, I meant set volume to sixty"
        expected = {"text": phrase, "voice": True}
        if boundary == "ordinary":
            phrase = "Set volume to sixty"
            expected["text"] = phrase
            followup(c, phrase)
        elif boundary == "typed":
            c.submit(phrase)
            expected.pop("voice")
        else:
            if boundary == "expiry":
                c.listener_event({"event": "expired", "token": 1})
            c.listener_event({"event": "wake"})
            c.listener_event({"event": "command", "text": phrase})
        assert json.loads(request.getvalue()) == expected
    assert c.session_previous_command == ""


def test_conversational_prefixes_preserve_learning_context(coordinator, monkeypatch):
    c = begin(coordinator, monkeypatch, key=None, text="OK, set the william to 30 percent")
    assert c.session_previous_command == "set the william to 30 percent"
    request = session.capture_action_request(c, monkeypatch)
    phrase = "Okay, no, I meant set the volume to 30 percent"
    followup(c, phrase)
    assert json.loads(request.getvalue()) == {
        "text": phrase,
        "voice": True,
        "previous_command": "set the william to 30 percent",
    }
