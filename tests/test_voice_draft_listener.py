"""A spoken launch-and-draft command retains literal text after its wake prefix."""

import importlib.util
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
SPEC = importlib.util.spec_from_file_location("draft_listener", SOURCE)
listener = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(listener)


@pytest.mark.parametrize("leading_only", [True, False])
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Open Mousepad and type Hello, World!", "Open Mousepad and type Hello, World!"),
        (
            "Could you open Text Editor and then dictate 'Testing?'",
            "Could you open Text Editor and then dictate 'Testing?'",
        ),
        ("Open Text Editor then type – Exact Case –", "Open Text Editor then type – Exact Case –"),
        ("Open Mousepad and type élan?", "Open Mousepad and type élan?"),
        ("Open Mousepad!", "Open Mousepad"),
        ("Should I open Mousepad?", "Should I open Mousepad"),
    ],
)
def test_strips_wake_separators_without_unpunctuating_the_draft(command, expected, leading_only):
    assert listener.command_after_wake("Hey Freefall, " + command, leading_only=leading_only) == expected


def test_quoted_wake_does_not_activate_a_draft():
    assert listener.command_after_wake("When I say Hey Freefall, open Mousepad and type Hello!") is None
