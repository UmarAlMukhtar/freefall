"""User interruption and replacement checks without GTK or input devices."""

import pytest
import test_voice_coordinator as fixtures


coordinator = fixtures.coordinator
voice = fixtures.voice


def start_and_queue(c, first="Open Files", pending="Open Calendar"):
    c.handle_command(first)
    active = c.action
    c.handle_command(pending)
    assert c.action is active and len(c.tasks.queued) == 1
    return active


def spoken(c, text, **fields):
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.listener_event({"event": "command", "text": text, **fields})


@pytest.mark.parametrize("depth", [0, 1])
def test_spoken_stop_drops_pending_and_discards_late_child_messages(coordinator, depth):
    c = coordinator
    active = start_and_queue(c)
    c.action_input_depth = depth
    spoken(c, "Wait, stop!")
    assert c.action is active and c.action_interrupted
    assert not c.tasks.queued and not c.tasks.paused
    c.on_event("action", active, {"event": "done", "text": "Unexpected old result"})
    c.on_event("action", active, {"event": "exit"})
    assert [request for _, _, request in c.launched] == ["Open Files"]
    assert "Unexpected old result" not in str(c.overlay.states)


def test_hold_suspends_unstarted_work_until_explicit_resume(coordinator):
    c = coordinator
    active = start_and_queue(c)
    spoken(c, "Hold on.")
    assert c.tasks.paused and c.action_interrupted
    c.on_event("action", active, {"event": "exit"})
    assert c.action is None and len(c.tasks.queued) == 1
    spoken(c, "Resume tasks")
    assert not c.tasks.paused and c.launched[-1][2] == "Open Calendar"


def test_guest_can_hold_active_input_but_cannot_resume_owner_queue(coordinator):
    c = coordinator
    active = start_and_queue(c)
    c.action_input_depth = 1
    spoken(c, "Hold on.", speaker="guest")
    assert c.tasks.paused and c.tasks.hidden and c.action_interrupted
    c.on_event("action", active, {"event": "exit"})
    spoken(c, "Resume tasks", speaker="guest")
    assert c.tasks.paused and c.action is None and len(c.tasks.queued) == 1


@pytest.mark.parametrize("exit_while_decoding", [False, True])
def test_explicit_redirect_supersedes_old_work_and_runs_once(coordinator, exit_while_decoding):
    c = coordinator
    active = start_and_queue(c)
    c.session_player = "spotify"
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    if exit_while_decoding:
        c.on_event("action", active, {"event": "exit"})
        assert len(c.launched) == 1
    c.listener_event({"event": "command", "text": "Wait, click the second one instead."})
    if not exit_while_decoding:
        assert c.action_interrupted and len(c.launched) == 1
        c.on_event("action", active, {"event": "exit"})
    assert [request for _, _, request in c.launched] == ["Open Files", "click the second one"]
    assert c.session_player is None and not c.tasks.queued
    c.on_event("action", active, {"event": "done", "text": "Unexpected old result"})
    assert "Unexpected old result" not in str(c.overlay.states)


def test_ambiguous_redirect_discards_old_work_and_asks_for_target(coordinator):
    c = coordinator
    active = start_and_queue(c)
    spoken(c, "No, the other one")
    assert c.action_interrupted and not c.tasks.queued
    assert "Which target did you mean?" in str(c.overlay.states)
    c.on_event("action", active, {"event": "exit"})
    assert c.action is None and len(c.launched) == 1


@pytest.mark.parametrize("depth", [0, 1])
def test_typing_takeover_suspends_old_queue_and_stop_frees_new_submit(coordinator, depth):
    c = coordinator
    active = start_and_queue(c)
    c.action_input_depth = depth
    c.typing_started()
    assert c.action_interrupted and c.tasks.paused and len(c.tasks.queued) == 1
    c.on_event("action", active, {"event": "exit"})
    assert len(c.launched) == 1
    c.submit("Stop")
    c.submit("Open Firefox")
    assert [request for _, _, request in c.launched] == ["Open Files", "Open Firefox"]
    assert not c.tasks.paused


def test_typed_hold_preserves_paused_queue(coordinator):
    c = coordinator
    active = start_and_queue(c)
    c.typing_started()
    c.submit("Hold on.")
    c.on_event("action", active, {"event": "exit"})
    assert c.action is None and c.tasks.paused and len(c.tasks.queued) == 1


def test_quoted_typed_queue_entry_does_not_become_a_stop(coordinator):
    c = coordinator
    c.handle_command("Open Files")
    active = c.action
    c.submit('"stop"')
    assert len(c.tasks.queued) == 1
    c.on_event("action", active, {"event": "done", "text": "Files opened"})
    c.on_event("action", active, {"event": "exit"})
    assert [request for _, _, request in c.launched] == ["Open Files", "stop"]
    assert c.action is not None and not c.action_interrupted


@pytest.mark.parametrize("phrase", ['"stop"', "Don't stop", "Type stop", "Stop the music", "Rest of the story"])
def test_literal_negated_and_media_phrases_are_not_interruptions(phrase):
    assert voice.control_command(phrase) is None


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize(
    "phrase, new_request",
    [
        ("Open Calculator", "Open Calculator"),
        ("Wait, open Calculator instead", "open Calculator"),
        ("Open Calculator instead", "Open Calculator"),
        ("Type Open Calculator", "Type Open Calculator"),
        ("No, the other one", None),
    ],
)
def test_held_queue_survives_regular_and_redirected_input(coordinator, typed, phrase, new_request):
    c = coordinator
    active = start_and_queue(c)
    c.session_control("pause")
    if typed:
        c.typing_started()
    assert c.tasks.paused and c.tasks_explicitly_held
    c.on_event("action", active, {"event": "exit"})
    if typed:
        c.submit(phrase)
    else:
        spoken(c, phrase)
    assert c.tasks.paused and c.action is None
    if "instead" in phrase:
        expected = [new_request]
    else:
        expected = ["Open Calendar"] + ([new_request] if new_request else [])
    assert [request.text for request in c.tasks.queued] == expected
    assert [request for _, _, request in c.launched] == ["Open Files"]
    c.session_control("resume")
    assert c.launched[-1][2] == expected[0]


@pytest.mark.parametrize("typed", [True, False])
def test_legacy_correction_updates_queued_request_without_resuming(coordinator, typed):
    c = coordinator
    active = start_and_queue(c)
    c.session_control("pause")
    c.on_event("action", active, {"event": "exit"})
    if typed:
        c.typing_started()
        c.submit("Actually open Calculator")
    else:
        spoken(c, "Actually open Calculator")
    assert c.tasks.paused and c.action is None
    assert [request.text for request in c.tasks.queued] == ["Actually open Calculator"]
    c.session_control("resume")
    assert c.launched[-1][2] == "Actually open Calculator"


@pytest.mark.parametrize("phrase", ["Stop the music", "Don't stop", "Open Firefox"])
def test_keyboard_open_and_reopen_preserves_pending_queue_until_resume(coordinator, phrase):
    c = coordinator
    active = start_and_queue(c)
    c.typing_started()
    c.on_event("action", active, {"event": "exit"})
    c.typing_started()
    c.submit(phrase)
    assert c.action is None and c.tasks.paused
    assert [request.text for request in c.tasks.queued] == ["Open Calendar", phrase]
    c.session_control("resume")
    assert c.launched[-1][2] == "Open Calendar"


@pytest.mark.parametrize(
    "phrase, remaining, prompt",
    [
        ("Don't click that.", [], "Stopped"),
        ("Don't close it.", [], "Stopped"),
        ("Wait, don't click.", ["Open Calendar"], "Which target did you mean?"),
        ("So long.", ["Open Calendar"], "I stopped the previous action"),
    ],
)
@pytest.mark.parametrize("exit_early", [False, True])
def test_input_interruption_quarantines_queue_and_drops_uncertain_words(
    coordinator, phrase, remaining, prompt, exit_early
):
    c = coordinator
    active = start_and_queue(c)
    c.action_input_depth = 1
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    assert c.tasks.paused and c.action_interrupted
    if exit_early:
        c.on_event("action", active, {"event": "exit"})
    c.listener_event({"event": "command", "text": phrase})
    if not exit_early:
        c.on_event("action", active, {"event": "exit"})
    assert c.tasks.paused == bool(remaining) and c.action is None
    assert [request.text for request in c.tasks.queued] == remaining
    assert [request for _, _, request in c.launched] == ["Open Files"]
    assert prompt in str(c.overlay.states)


@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize("exit_early", [True, False])
def test_standalone_launch_after_input_interruption_requires_empty_queue(coordinator, pending, exit_early):
    c = coordinator
    c.handle_command("Open Files")
    first = c.action
    if pending:
        c.handle_command("Open Calendar")
    c.session_player = "spotify"
    c.action_input_depth = 1
    c.listener_event({"event": "wake"})
    if exit_early:
        c.on_event("action", first, {"event": "exit"})
    c.listener_event({"event": "command", "text": "Open Notes"})
    if not exit_early:
        assert [request for _, _, request in c.launched] == ["Open Files"]
        c.on_event("action", first, {"event": "exit"})
    assert c.session_player is None
    expected = ["Open Files"] if pending else ["Open Files", "Open Notes"]
    assert [request for _, _, request in c.launched] == expected
    assert c.tasks.paused == pending
