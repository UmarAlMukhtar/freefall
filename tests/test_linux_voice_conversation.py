"""Exercise the bounded local-text follow-up contract without UI or network."""

import importlib.util
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/conversation.py"
spec = importlib.util.spec_from_file_location("voice_conversation_under_test", SCRIPT)
conversation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(conversation)


def test_clean_turn_returns_independent_copy():
    turn = {"question": "What is a planet?", "answer": "A body that orbits a star."}
    assert conversation.clean_turn(turn) == turn
    assert conversation.clean_turn(turn) is not turn


@pytest.mark.parametrize(
    "bad",
    [
        None,
        True,
        [],
        {},
        {"question": "x"},
        {"question": "x", "answer": "y", "other": "z"},
        {"question": "x", "answer": 1},
        {"question": "x", "answer": " "},
        {"question": "x", "answer": "x" * 401},
        {"question": "x\nnew", "answer": "y"},
    ],
)
def test_invalid_schema_or_bounds_rejected(bad):
    assert conversation.clean_turn(bad) is None


@pytest.mark.parametrize(
    "private",
    [
        "Type my text",
        "Dictate shopping list",
        "Please paste this",
        "Password is example",
        "Give me the API key",
        "The PIN is 1234",
        "Value is 491 123 4567",
        "sk-private-example",
        "somebody@local.example",
        "Bearer example",
        "token ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "A credit card",
        "Insert text today",
    ],
)
def test_private_content_rejected_on_both_sides(private):
    assert conversation.clean_turn({"question": private, "answer": "Okay"}) is None
    assert conversation.clean_turn({"question": "Question", "answer": private}) is None


@pytest.mark.parametrize(
    "utterance",
    [
        "Make it shorter",
        "Explain that",
        "why?",
        "How so?",
        "Give me an example",
        "In one sentence.",
        "A bit more detail",
        "What about that?",
        "Say that again",
        "Please tell me more",
        "Could you simplify that?",
        "Can you elaborate?",
        "Make your answer clearer, please",
        "Repeat your answer",
        "In two sentences",
    ],
)
def test_only_complete_conversational_edits_qualify(utterance):
    assert conversation.text_followup(utterance)


@pytest.mark.parametrize(
    "utterance",
    [
        None,
        "",
        "Open the calculator",
        "Why is my window not opening?",
        "Make it fullscreen",
        "Make it shorter and click save",
        "Explain that password",
        "Repeat that, then open the browser",
        "Say that again in the terminal",
        "Type that",
        "Give me an example in the text box",
        "Make this window smaller",
        "Why? Close that app.",
        "Explain that\nopen Firefox",
        "Delete it",
        "Open that again",
        "Make it shorter" + " " * 401,
    ],
)
def test_no_mixed_actions_private_requests_or_unsafe_inputs(utterance):
    assert not conversation.text_followup(utterance)
