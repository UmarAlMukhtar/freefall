"""Privacy boundaries for opening an app and dictating one literal."""

import pytest
import test_voice_mixed_coordinator as mixed


coordinator = mixed.coordinator
bridge = mixed.bridge
voice = mixed.voice


@pytest.mark.parametrize(
    "utterance",
    [
        'Open Notes and type Café, 世界! "Read, Edit."',
        "Open Notes then dictate Wait — an em dash, and a period.",
        "Open Notes and type My private API key is abc-123.",
    ],
)
def test_exact_draft_is_private_before_memory_and_correction(bridge, monkeypatch, utterance):
    c, _, _, sent = bridge

    def unexpected_access():
        pytest.fail("A private draft must not resolve a memory scope")

    monkeypatch.setattr(voice, "spoken_memory_enabled", unexpected_access)
    assert voice.draft_request.parse(utterance) is not None
    c.session_player = "spotify"
    c.session_screen_context = True
    c.session_previous_command = "An unrelated command"
    c.session_correction_key = "a" * 64
    c.session_conversation = {"question": "Older question", "answer": "Older answer"}
    c.handle_command(utterance, followup=True)
    assert sent == [(utterance, {"voice": True})]
    assert c.tasks.active.private and not c.tasks.active.correction and c.dictating
    assert c.tasks.active.label == "Private request" and not c.heard_command
    assert c.overlay.states[-1][1] == "Inserting dictated text"
    child = c.action
    c.on_event("action", child, {"event": "done", "text": utterance, "detail": utterance})
    c.on_event("action", child, {"event": "exit"})
    assert c.overlay.states[-1][1] == "Text inserted."
    assert utterance not in str(c.overlay.states) and list(c.tasks.recent) == ["Done · Private request"]
    assert c.session_player is None and c.session_conversation is None


def test_typed_exact_draft_keeps_quoted_literal_and_trailing_spaces(bridge):
    c, _, _, sent = bridge
    utterance = 'Open Notes and type "Café, 世界!"  '
    c.submit(utterance)
    assert sent == [(utterance, {})]
    assert c.tasks.active.private and not c.action_can_follow


@pytest.mark.parametrize(
    ("title", "expected_detail"),
    [
        ("Confirm your stop shortcut", "Press your configured Freefall stop shortcut once now."),
        ("Stop shortcut ready", "Press it again at any time to stop."),
        ("Preparing your view", "Using the monitor approved in Freefall settings."),
        ("Checking for an empty draft field", ""),
    ],
)
def test_supervised_draft_status_reconstructs_safe_copy(bridge, title, expected_detail):
    c, _, _, _ = bridge
    c.handle_command("Open Notes and type PRIVATE-DRAFT")
    c.action_gate = True
    c.input_tickets = [("input", 1)]
    c.on_event("action", c.action, {"event": "status", "text": title, "detail": "PRIVATE-DRAFT"})
    assert c.overlay.states[-1] == ("working", title, expected_detail)
    assert "PRIVATE-DRAFT" not in str(c.overlay.states)


@pytest.mark.parametrize(
    ("utterance", "gated", "ticket_scope", "title"),
    [
        ("Open Notes and type PRIVATE-DRAFT", False, "input", "Confirm your stop shortcut"),
        ("Open Notes and type PRIVATE-DRAFT", True, None, "Confirm your stop shortcut"),
        ("Open Notes and type PRIVATE-DRAFT", True, "capture", "Confirm your stop shortcut"),
        ("Type PRIVATE-DRAFT", True, "input", "Confirm your stop shortcut"),
        ("Open Notes and type PRIVATE-DRAFT", True, "input", "Confirm your stop shortcut PRIVATE-DRAFT"),
    ],
)
def test_only_gated_drafts_can_show_fixed_status(bridge, utterance, gated, ticket_scope, title):
    c, _, _, _ = bridge
    c.handle_command(utterance)
    c.action_gate = gated
    c.input_tickets = [(ticket_scope, 1)] if ticket_scope else []
    c.on_event("action", c.action, {"event": "status", "text": title, "detail": "PRIVATE-DRAFT"})
    assert c.overlay.states[-1] == ("working", "Inserting dictated text", "")
    assert "PRIVATE-DRAFT" not in str(c.overlay.states)


def test_app_preview_hides_possible_second_clause_even_after_unstable_transcription(bridge):
    c, _, _, _ = bridge
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": "Open Notes"})
    assert c.overlay.preview_text == "Open Notes"
    c.listener_event({"event": "partial", "text": "Open Notes and a few very private words"})
    assert not c.overlay.preview_text
    c.listener_event({"event": "partial", "text": "a few very private words"})
    assert not c.overlay.preview_text


@pytest.mark.parametrize(
    "partial",
    [
        "Launch Editor then t PRIVATE-DRAFT",
        "Please launch Editor, then t PRIVATE-DRAFT",
        "Could you launch Editor and t SECRET",
    ],
)
def test_launch_preview_redacts_partial_draft_cues(bridge, partial):
    c, _, _, _ = bridge
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": partial})
    assert not c.overlay.preview_text


@pytest.mark.parametrize(
    "final",
    [
        {"event": "command", "text": "Launch Editor and PRIVATE-DRAFT"},
        {"event": "command", "text": "Type PRIVATE-DRAFT"},
        {"event": "empty", "reason": "incomplete_app_launch"},
    ],
)
def test_lost_final_draft_grammar_cannot_dispatch_or_expose_partial(bridge, final):
    c, _, _, sent = bridge
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": "Launch Editor then type PRIVATE-DRAFT"})
    c.listener_event({"event": "thinking"})
    c.listener_event(final)
    assert not sent and c.action is None and not c.session_app
    assert "I couldn't confirm the draft" in str(c.overlay.states)
    assert "PRIVATE-DRAFT" not in str(c.overlay.states)


def test_hidden_preview_does_not_prevent_ordinary_launch_then_click(bridge):
    c, _, _, sent = bridge
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": "Open Notes then click"})
    assert not c.overlay.preview_text
    c.listener_event({"event": "command", "text": "Open Notes then click Filters"})
    assert sent == [("Open Notes then click Filters", {"voice": True})]


@pytest.mark.parametrize(
    "utterance",
    [
        "Open Notes and type",
        "Open Notes and select all and type PRIVATE-PENDING",
        "Actually open Notes and type SECRET",
    ],
)
def test_rejected_or_queued_mixed_attempt_does_not_surface_text(bridge, utterance):
    c, _, _, sent = bridge
    c.handle_command("Open Calendar")
    first = c.action
    c.handle_command(utterance)
    assert len(sent) == 1
    assert c.tasks.queued[0].private and not c.tasks.queued[0].correction
    assert c.tasks.queued[0].label == "Private request"
    c.on_event("action", first, {"event": "done", "text": "Calendar opened"})
    c.on_event("action", first, {"event": "exit"})
    assert sent[-1] == (utterance, {"voice": True})
    c.on_event("action", c.action, {"event": "error", "text": utterance, "detail": utterance})
    assert c.overlay.states[-1][1] == "Could not insert dictated text."
    assert utterance not in str(c.overlay.states)


def test_guest_cannot_open_an_app_or_insert_private_draft(bridge):
    c, _, _, sent = bridge
    c.handle_command("Open Notes and type PRIVATE-SEED", speaker="guest")
    assert not sent and not c.tasks.queued and c.tasks.active is None
    assert "PRIVATE-SEED" not in str(c.overlay.states)


def test_uncertain_private_draft_after_input_interruption_does_not_launch(bridge):
    c, _, _, sent = bridge
    c.handle_command("Open Calendar")
    first = c.action
    c.action_input_depth = 1
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": "Open Notes and type PRIVATE-SEED"})
    c.on_event("action", first, {"event": "exit"})
    assert [request for request, _ in sent] == ["Open Calendar"]
    assert "PRIVATE-SEED" not in str(c.overlay.states)
