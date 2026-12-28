"""The privacy panel owns the interaction and suspends the microphone."""

import sys
from types import SimpleNamespace

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator


@pytest.fixture
def panel(coordinator, monkeypatch):
    c = coordinator
    pending = []
    instances = []

    class Panel:
        def __init__(self, *, on_close, on_enroll, can_enroll):
            self.on_close = on_close
            self.on_enroll = on_enroll
            self.can_enroll = can_enroll
            self.closed = False
            instances.append(self)

        def present(self):
            pass

        def close(self):
            self.closed = True
            self.on_close()

    monkeypatch.setitem(sys.modules, "memory_panel", SimpleNamespace(MemoryPanel=Panel))
    monkeypatch.setattr(c.glib, "idle_add", lambda fn, *args: pending.append((fn, args)), raising=False)
    return instances, pending


def drain(pending):
    for fn, args in pending:
        fn(*args)
    pending.clear()


def test_panel_suspends_voice_and_restores_listener(coordinator, panel):
    c = coordinator
    instances, pending = panel
    c.overlay.on_memory()
    assert c.listener is None and c.memory_panel is instances[-1]
    c.start_listener()
    c.submit("Open Firefox")
    c.handle_command("Open Spotify", speaker="guest")
    assert not c.launched
    instances[-1].close()
    drain(pending)
    assert c.listener is not None and not c.paused


def test_panel_preserves_initial_pause_and_explicit_pause(coordinator, panel):
    c = coordinator
    instances, pending = panel
    c.overlay.on_memory()
    c.pause()
    instances[-1].close()
    drain(pending)
    assert c.listener is None and c.paused
    c.overlay.on_memory()
    assert not instances[-1].can_enroll()
    instances[-1].close()
    drain(pending)
    assert c.listener is None and c.paused


def test_lock_closes_dialog_and_invalidates_enrollment(coordinator, panel):
    c = coordinator
    instances, pending = panel
    c.overlay.on_memory()
    c.apply_lock(True)
    assert instances[-1].closed
    instances[-1].on_enroll()
    drain(pending)
    assert not c.launched and c.listener is None and c.locked


def test_enrollment_acquires_microphone_before_idle_restore(coordinator, panel):
    c = coordinator
    instances, pending = panel
    c.overlay.on_memory()
    assert instances[-1].can_enroll()
    instances[-1].close()
    instances[-1].on_enroll()
    drain(pending)
    assert c.calibrating
    assert [kind for kind, _, _ in c.launched] == ["action"]
    assert "speaker_setup.py" in " ".join(c.launched[-1][1])


def test_busy_and_locked_attempts_cannot_open_panel(coordinator, panel):
    c = coordinator
    instances, _ = panel
    c.intent_active = True
    c.overlay.on_memory()
    c.intent_active = False
    c.action = object()
    c.overlay.on_memory()
    c.action = None
    c.locked = True
    c.overlay.on_memory()
    assert not instances


@pytest.mark.parametrize(
    "typed,speaker,expected",
    [
        (False, "owner", "Yes, your voice matched for that request."),
        (False, "guest", "I couldn't confirm a voice match"),
        (False, None, "Voice matching isn't enrolled yet."),
        (True, None, "Voice matching needs a spoken request."),
    ],
)
def test_speaker_status_is_local_and_bound_to_request(coordinator, typed, speaker, expected):
    import io

    c = coordinator
    c.listener = SimpleNamespace(stdin=io.StringIO())
    c.handle_command("Do you recognize my voice?", typed=typed, speaker=speaker)
    assert not c.launched
    assert expected in c.overlay.states[-1][1]
    if speaker == "owner":
        assert c.followup_token is not None and c.session_speaker == "owner"
    elif speaker == "guest" or typed:
        assert c.followup_token is None


def test_guest_speaker_status_preserves_pending_owner_action(coordinator):
    c = coordinator
    c.handle_command("Tell me a story", speaker="owner")
    action = c.action
    c.handle_command("Do you recognise me?", speaker="guest")
    assert c.action is action and c.action_hidden
    assert "couldn't confirm" in c.overlay.states[-1][1]


def test_literal_or_compound_dictation_is_not_speaker_status(coordinator):
    assert fixtures.voice.control_command("Type Do you recognize my voice?") is None
    assert fixtures.voice.control_command("Do you recognize my voice and type yes") is None
    assert fixtures.voice.control_command("Does my voice match?") == "speaker_status"


def test_panel_hides_overlay_until_closed_even_if_idle_or_paused(coordinator, panel):
    c = coordinator
    instances, pending = panel
    c.overlay.on_memory()
    assert c.overlay.hidden
    c.idle()
    assert c.overlay.hidden
    c.pause()
    assert c.overlay.hidden
    instances[-1].close()
    assert c.overlay.hidden
    drain(pending)
    assert not c.overlay.hidden and c.paused


def test_lock_while_panel_open_never_restores_overlay(coordinator, panel):
    c = coordinator
    _, pending = panel
    c.overlay.on_memory()
    c.apply_lock(True)
    drain(pending)
    c.idle()
    assert c.overlay.hidden


def test_failed_panel_launch_restores_overlay(coordinator, panel):
    c = coordinator
    module = sys.modules["memory_panel"]

    def fail(**kwargs):
        raise OSError("dialog unavailable")

    module.MemoryPanel = fail
    c.overlay.on_memory()
    assert c.memory_ticket is None and not c.overlay.hidden
