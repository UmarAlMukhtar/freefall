"""Speaker verification separates personal commands from basic guest requests."""

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator


@pytest.fixture
def requests(coordinator, monkeypatch):
    c = coordinator
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(fixtures.voice, "spoken_memory_enabled", lambda: False)
    launch = c.launch
    captured = []

    def capture(kind, argv, request=None):
        captured.append(dict(c.request_metadata))
        return launch(kind, argv, request)

    c.launch = capture
    return captured


@pytest.mark.parametrize("speaker,expected", [("owner", {"voice": True, "personal": True}), (None, {"voice": True})])
def test_personal_metadata(coordinator, requests, speaker, expected):
    coordinator.handle_command("Tell me a story", speaker=speaker)
    assert requests == [expected]


def test_keyboard_is_explicitly_personal(coordinator, requests):
    coordinator.submit("What is a nebula?")
    assert requests == [{"personal": True}]


def test_owner_dictation_never_personal(coordinator, requests):
    coordinator.handle_command("Type quiet words", speaker="owner")
    assert requests == [{"voice": True}]


@pytest.mark.parametrize("text", ["What time is it?", "Add two plus three"])
def test_guest_basic_command_never_dispatches(coordinator, requests, text):
    coordinator.handle_command(text, speaker="guest")
    assert coordinator.state == "done"
    assert not requests


@pytest.mark.parametrize("text", ["Open calculator and add two plus three", "Open Firefox", "What is my name?"])
def test_guest_denied_without_dispatch_or_echo(coordinator, requests, text):
    coordinator.handle_command(text, speaker="guest")
    assert coordinator.state == "error"
    assert text not in repr(coordinator.overlay.states)
    assert not requests


def test_guest_does_not_cancel_owner_action(coordinator, requests):
    coordinator.handle_command("Open Firefox", speaker="owner")
    action = coordinator.action
    coordinator.handle_command("Open Spotify", speaker="guest")
    assert coordinator.action is action
    assert len(requests) == 1


def test_spoken_enrollment_requires_keyboard(coordinator, requests):
    coordinator.handle_command("Enroll my voice", speaker="owner")
    assert not requests
    assert coordinator.state == "done"


def test_typed_enrollment_starts_guided_child(coordinator, requests):
    coordinator.submit("Enroll my voice")
    assert coordinator.calibrating
    assert "speaker_setup.py" in " ".join(coordinator.launched[-1][1])


def test_no_other_speaker_gets_context(coordinator, requests):
    c = coordinator
    c.session_conversation = {"question": "What is a nebula?", "answer": "A cloud of dust and gas."}
    c.session_speaker = "owner"
    c.handle_command("Tell me more", speaker=None, followup=True)
    assert requests == [{"voice": True}]
    assert c.session_conversation is None


def test_guest_hides_late_owner_result_until_next_owner_request(coordinator, requests):
    c = coordinator
    c.handle_command("What personal details do you remember?", speaker="owner")
    owner_process = c.action
    c.handle_command("What time is it?", speaker="guest")
    assert c.action is owner_process
    after_guest = len(c.overlay.states)
    c.action_event({"event": "status", "text": "Private progress"})
    c.action_event({"event": "done", "text": "Private answer", "local_chat": True})
    c.action_event({"event": "exit"})
    assert c.action is None
    assert c.session_conversation is None
    assert not c.heard_command
    assert not any("Private" in repr(x) for x in c.overlay.states[after_guest:])
    assert "personal details" not in repr(c.overlay.states[after_guest:])
    c.handle_command("Tell me a story", speaker="owner")
    c.action_event({"event": "done", "text": "Once upon a time."})
    assert "Once upon a time." in repr(c.overlay.states[-1])


def test_explicit_open_memory_allows_unverified_local_speech(coordinator, requests, monkeypatch):
    monkeypatch.setattr(fixtures.voice, "spoken_memory_enabled", lambda: True)
    coordinator.handle_command("Tell me a story")
    assert requests == [{"voice": True, "personal": True}]
    assert coordinator.action_speaker is None


@pytest.mark.parametrize(
    "text,speaker,backend,expected",
    [
        ("Type quiet words", None, "local", [{"voice": True}]),
        ("Open Firefox", "guest", "local", []),
        ("Tell me a story", None, "remote", [{"voice": True}]),
    ],
)
def test_open_memory_does_not_expand_other_access(coordinator, requests, monkeypatch, text, speaker, backend, expected):
    monkeypatch.setattr(fixtures.voice, "spoken_memory_enabled", lambda: True)
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    coordinator.handle_command(text, speaker=speaker)
    assert requests == expected


def test_open_memory_revoked_between_request_and_followup(coordinator, requests, monkeypatch):
    c = coordinator
    c.session_conversation = {"question": "What do you remember?", "answer": "Your favourite colour is green."}
    c.session_speaker = None
    c.session_personal = True
    monkeypatch.setattr(fixtures.voice, "spoken_memory_enabled", lambda: False)
    c.handle_command("Tell me more", speaker=None, followup=True)
    assert requests == [{"voice": True}]
    assert c.session_conversation is None
