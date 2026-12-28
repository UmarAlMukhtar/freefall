"""App-launch withdrawals through the supervisor and input exit barrier."""

from pathlib import Path
import subprocess
import sys

import pytest
import test_voice_mixed_coordinator as mixed


bridge = mixed.bridge
coordinator = mixed.coordinator
voice = mixed.voice


STOPS = [
    "Stop opening Calculator.",
    "Please stop opening Calculator.",
    "Stop launching Spotify.",
    "Stop, don't open Calculator.",
    "Stop, that's the wrong app.",
    "Cancel the launch.",
    "Stop doing that.",
    "Never mind, stop.",
    "Please cancel that action.",
    "Don't open Calculator.",
    "Stop that launch.",
    "Hold on, cancel the launch.",
    "Cancel opening the app.",
    "Stop opening the app.",
    "Stop launching the app.",
    "Please stop launching that application.",
    "Stop, cancel opening it.",
    "Stop, stop, please don't open the app.",
]
WRONG_TARGET_WITHDRAWALS = [
    "Stop, that's the wrong one.",
    "Stop, wrong app.",
    "No, that’s the wrong app.",
    "Stop. Don’t click that.",
    "Wait, that is the wrong tab.",
    "Cancel, wrong link.",
    "No, wrong target.",
    "Stop stop that's the wrong control.",
    "Cancel. Stop. Don't press that button.",
    "Stop, not that one.",
    "Stop, not this one.",
    "Stop not this target.",
    "Cancel. Not that tab.",
    "Stop, wrong choice.",
    "Stop: that is the wrong window.",
    "Stop! That's the wrong gesture.",
    "Cancel, that was the wrong item.",
    "Never mind, wrong tab.",
    "Stop and don't click that.",
    "Stop, that.",
    "Stop, now.",
]


@pytest.mark.parametrize("phrase", STOPS + WRONG_TARGET_WITHDRAWALS)
@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("depth", [0, 1, 2])
def test_pending_launch_and_queue_stop_before_stale_dispatch(coordinator, phrase, typed, depth):
    c = coordinator
    c.handle_command("Open Calculator")
    active = c.action
    c.handle_command("Open Calendar")
    assert c.tasks.queued
    c.action_input_depth = depth
    if depth == 2:
        c.action_gate = True
        c.input_tickets.append(("input", 1))
    if typed:
        c.submit(phrase)
    else:
        c.listener_event({"event": "wake"})
        c.listener_event({"event": "thinking"})
        c.listener_event({"event": "command", "text": phrase})
    assert c.action_interrupted and not c.tasks.queued and not c.input_tickets
    c.on_event("action", active, {"event": "done", "text": "Stale result"})
    c.on_event("action", active, {"event": "exit"})
    assert [request for _, _, request in c.launched] == ["Open Calculator"]
    assert "Stale result" not in str(c.overlay.states)


@pytest.mark.parametrize(
    "phrase",
    [
        "Stop playing music.",
        "Stop. Playing music.",
        "Stop, playing music.",
        "Stop, the music.",
        "Stop: my current track.",
        "Stop Spotify.",
        "Don't stop opening Calculator.",
        "Did you stop opening Calculator?",
        "Pause Spotify.",
        "Type stop opening Calculator.",
        "Open Notes and type Don’t open Calculator.",
        "Stop opening Calculator and click Filters.",
        "Stop lunching the app.",
        "Don't stop opening the app.",
        "Type stop launching the app.",
        "Did you cancel opening the app?",
        '"Stop opening Calculator."',
        "Is that the wrong app?",
        "Why did you click the wrong link?",
        "That isn't the wrong app.",
        "Please type No, that’s the wrong tab.",
        "Open Notes and type Stop. Don't click that.",
        "No, not that one.",
        "Don't stop, not that one.",
        "Type stop not this one.",
        "Stop and play music.",
        "Stop not there.",
        "Stop, not there?",
        "Don't stop, not there.",
        "Type Stop, not there.",
    ],
)
def test_media_queries_negation_and_literal_text_are_not_cancellations(phrase):
    assert voice.control_command(phrase) is None


def test_without_explicit_stop_a_relative_rejection_still_clarifies():
    assert voice.redirect_text("No, not that one.") == ""


def test_stop_listening_with_pause_keeps_microphone_control():
    assert voice.control_command("Stop, listening.") == "pause"


@pytest.mark.parametrize(
    "phrase",
    [
        "Stop, then click the button.",
        "Stop; and then highlight the app.",
        "Stop that network!",
        "Stop this heading.",
        "Stop not from the top.",
    ],
)
def test_unclear_spoken_stop_holds_pending_work_until_resume(coordinator, phrase, monkeypatch):
    monkeypatch.setattr(sys.modules[voice.pending_stop_hold.__module__], "known_app", lambda _: False)
    assert voice.control_command(phrase) is None
    c = coordinator
    c.handle_command("Open Browser")
    active = c.action
    c.handle_command("Open Calculator")
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.on_event("action", active, {"event": "exit"})
    c.listener_event({"event": "command", "text": phrase})

    assert c.tasks.paused and c.action is None
    assert [request.text for request in c.tasks.queued] == ["Open Calculator"]
    assert [request for _, _, request in c.launched] == ["Open Browser"]

    c.session_control("resume")
    assert not c.tasks.paused and not c.tasks.queued
    assert [request for _, _, request in c.launched] == ["Open Browser", "Open Calculator"]


@pytest.mark.parametrize("phrase", ["Stop that network!", "Stop, then click the button."])
def test_unclear_stop_with_no_pending_work_keeps_ordinary_idle_routing(coordinator, phrase):
    c = coordinator
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "command", "text": phrase})
    assert not c.tasks.paused
    assert [request for _, _, request in c.launched] == [phrase]


@pytest.mark.parametrize(
    "phrase",
    [
        "Stop that Spotify.",
        "Stop this music.",
        "Stop this Firefox.",
        "Stop that network?",
        '"Stop that network."',
        "Don't stop that network.",
        "Please type stop that network.",
        "Stop this listening.",
        "Stop, listening.",
    ],
)
def test_pending_stop_grammar_preserves_app_media_and_non_controls(monkeypatch, phrase):
    tasks = sys.modules[voice.pending_stop_hold.__module__]
    monkeypatch.setattr(tasks, "known_app", lambda name: name == "firefox")
    assert not voice.pending_stop_hold(phrase, spoken=True)


def test_unclassified_typed_stop_is_not_a_pending_hold():
    assert not voice.pending_stop_hold("Stop that network!", spoken=False)


@pytest.mark.parametrize("phrase", WRONG_TARGET_WITHDRAWALS)
@pytest.mark.parametrize("reported_done", [True, False])
def test_wrong_target_withdrawal_clears_pending_queue_if_child_exits_mid_turn(coordinator, phrase, reported_done):
    c = coordinator
    c.handle_command("Open Calculator")
    active = c.action
    c.handle_command("Open Calendar")
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    if reported_done:
        c.on_event("action", active, {"event": "done", "text": "Calculator opened"})
    c.on_event("action", active, {"event": "exit"})
    assert [request for _, _, request in c.launched] == ["Open Calculator"]
    c.listener_event({"event": "command", "text": phrase})
    c.session_control("resume")
    assert not c.tasks.queued and c.action is None
    assert [request for _, _, request in c.launched] == ["Open Calculator"]


@pytest.mark.parametrize(
    "phrase",
    [
        "Wait, maybe that's the wrong tab.",
        "No, I think that's the wrong link.",
        "Stop! Run, yeah!",
        "Stop, not that way.",
        "Stop, not now.",
        "Stop, not there.",
        "Stop; not until later.",
        "Stop — I need to check first.",
        "Stop… a different direction.",
        "Please stop: that wasn't what I asked.",
    ],
)
def test_uncertain_wrong_target_holds_pending_queue(coordinator, phrase):
    c = coordinator
    c.handle_command("Open Calculator")
    active = c.action
    c.handle_command("Open Calendar")
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.on_event("action", active, {"event": "exit"})
    c.listener_event({"event": "command", "text": phrase})
    assert c.tasks.paused and c.action is None
    assert [request.text for request in c.tasks.queued] == ["Open Calendar"]
    assert [request for _, _, request in c.launched] == ["Open Calculator"]


@pytest.mark.parametrize("phrase", ["Cancelled opening the app.", "Canceled launching Calculator."])
@pytest.mark.parametrize("typed", [False, True])
def test_subjectless_past_tense_launch_cancellation_requires_pending_work(coordinator, phrase, typed):
    c = coordinator
    c.handle_command("Open Calculator")
    active = c.action
    c.handle_command("Open Calendar")
    if typed:
        c.submit(phrase)
        c.on_event("action", active, {"event": "exit"})
    else:
        c.listener_event({"event": "wake"})
        c.listener_event({"event": "thinking"})
        c.on_event("action", active, {"event": "exit"})
        c.listener_event({"event": "command", "text": phrase})
    assert [request for _, _, request in c.launched] == ["Open Calculator"]
    assert not c.tasks.queued
    assert voice.control_command(phrase) is None
    c.submit(phrase)
    assert c.launched[-1][2] == phrase


@pytest.mark.parametrize(
    "phrase",
    [
        "I cancelled opening the app.",
        "Cancelled opening the app?",
        "Cancelled playing music.",
        "Type cancelled opening the app.",
        "Cancelled lunching the app.",
    ],
)
def test_status_reports_queries_literal_and_media_are_not_past_tense_withdrawals(phrase):
    assert not voice.cancelled_launch_report(phrase)


@pytest.mark.parametrize("typed", [False, True])
@pytest.mark.parametrize("verb", ["open", "launch"])
def test_explicit_launch_repairs_app_clarification_without_learning(bridge, typed, verb):
    c, _, _, sent = bridge
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "thinking"})
    c.listener_event({"event": "empty", "reason": "incomplete_app_launch"})
    token = c.followup_token
    assert c.session_app and token is not None and not sent
    c.listener_event({"event": "armed", "token": token, "continuous": True})
    phrase = f"No, I meant {verb} Calculator."
    if typed:
        c.typing_started()
        c.submit(phrase)
    else:
        c.listener_event({"event": "wake", "token": token})
        c.listener_event({"event": "command", "token": token, "text": phrase})
    assert len(sent) == 1 and sent[0][0] == f"{verb} Calculator"
    assert sent[0][1].keys().isdisjoint({"correction_key", "previous_command", "conversation"})


def test_first_cancellation_works_without_voice_directory_on_sys_path():
    module = Path(voice.__file__).resolve()
    script = (
        "from pathlib import Path\n"
        "import runpy, sys\n"
        "module = Path(sys.argv[1])\n"
        "assert str(module.parent) not in sys.path\n"
        "namespace = runpy.run_path(str(module))\n"
        "sys.path[:] = [item for item in sys.path if item != str(module.parent)]\n"
        "sys.modules.pop('local_actions', None)\n"
        "assert namespace['control_command']('Please stop opening Calculator.') == 'stop'\n"
    )
    subprocess.run([sys.executable, "-I", "-B", "-c", script, str(module)], check=True, timeout=10)
