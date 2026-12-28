"""Regression tests for full-clause interruptions and spoken corrections."""

import importlib.util
from pathlib import Path
import sys

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
spec = importlib.util.spec_from_file_location("voice_interrupt_session_tasks", VOICE / "session_tasks.py")
tasks = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tasks
spec.loader.exec_module(tasks)


@pytest.mark.parametrize(
    "text",
    [
        "Wait, stop!",
        "No — stop.",
        "Stop it.",
        "Cancel that.",
        "Wait, don’t do that.",
        "Stop what you’re doing.",
        "Could you please stop what you are doing?",
        "Um, wait. Please cancel that, thanks.",
        "Wait, do not go ahead.",
        "Stop now.",
        "Stop, stop!",
        "No stop stop stop",
        "Please stop right now.",
        "Cancel the current request.",
        "Wait! Don’t click that.",
        "Hold on, do not press that button.",
        "No, don't close that window.",
        "Don’t click that.",
        "Do not close it.",
    ],
)
def test_complete_cancellation(text):
    assert tasks.interruption_control(text) == "stop"


@pytest.mark.parametrize("text", ["Hold on.", "Wait!", "Hang on a second.", "Could you wait a moment?", "Uh, hold on."])
def test_standalone_hold(text):
    assert tasks.interruption_control(text) == "pause_tasks"


@pytest.mark.parametrize(
    "text",
    [
        "Don't stop.",
        "Wait, do not cancel.",
        "He said ‘Stop it’.",
        "“Wait, stop!”",
        "Stop the music.",
        "Pause it.",
        "Stop playing.",
        "Type stop.",
        "Wait, say stop.",
        "Stop listening.",
        "Pause tasks.",
        "Stop, then click the button.",
        "Wait, stop the presentation.",
        "Wait, type cancel that.",
        "Please mute the microphone.",
        "Don't stop now.",
        "Wait, don't stop playing.",
        "Wait, don't pause the music.",
        "Wait, don't say that.",
        "If I tell you not to click it, what happens?",
        "She said ‘Do not close it.’",
        "Type don’t click that.",
    ],
)
def test_other_intents_are_not_cancellations(text):
    assert tasks.interruption_control(text) is None


@pytest.mark.parametrize(
    ("text", "replacement"),
    [
        ("Wait, click the second one instead.", "click the second one"),
        ("No, point to Filters instead.", "point to Filters"),
        ("Actually, open my browser instead.", "open my browser"),
        ("No, the other one.", ""),
        ("Hold on, that one instead, please.", ""),
        ("Wait, click the second one.", "click the second one"),
        ("Wait, no, click the second one.", "click the second one"),
        ("Click the second one instead.", "Click the second one"),
        ("Can you open the second one instead?", "open the second one"),
        ("No, open the other one instead.", ""),
        ("No, not that one.", ""),
        ("Wait, don’t click the button yet.", ""),
        ("Wait, don’t click.", ""),
        ("Wait, click Filters or maybe Sort instead.", ""),
        ("Wait, click Filters, don't click Sort instead.", ""),
        ("Wait, don't click Filters, click Sort instead.", ""),
    ],
)
def test_spoken_redirection(text, replacement):
    assert tasks.redirect_text(text) == replacement
    assert tasks.Request(text, False, False, None, False).correction


@pytest.mark.parametrize(
    "text",
    [
        "Do not click the second one instead.",
        "What if I click the second one instead?",
        "Wait, don't stop the music yet.",
        "No, don't pause it yet.",
        "“No, click the second one instead.”",
        "No, type the other one instead.",
        "No, open my password manager instead.",
        "Wait, click the button and type a sentence instead.",
        "No, I meant Click the second one.",
        "Actually, open my browser.",
        "Wait, don't stop playing.",
        "Report what happens when I say click Filters instead.",
        "Open Calculator.",
        "Click Filters?",
        "Can you open Calculator?",
        "Click the button labelled “Instead”.",
        "Open ‘Wait, click Filters instead.’",
    ],
)
def test_unrelated_or_legacy_redirections_are_left_unmodified(text):
    assert tasks.redirect_text(text) is None


@pytest.mark.parametrize(
    "text",
    ["No, I meant Click the second one.", "I meant open Brave.", "Correction, use Brave.", "Actually open Brave."],
)
def test_legacy_learning_requests_retain_correction_status(text):
    assert tasks.Request(text, False, False, None, False).correction


def test_private_correction_priority_is_denied():
    assert not tasks.Request("No, open my browser instead.", False, False, None, True).correction
    assert not tasks.Request("Actually type a sentence.", False, False, None, False).correction
