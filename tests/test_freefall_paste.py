"""Pasted keyboard examples use the same command router as spoken requests."""

import pytest

from test_voice_coordinator import coordinator as coordinator


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ('"Hey Freefall, open Calculator"', "open Calculator"),
        ("“Hey Freefall, what's on my screen?”", "what's on my screen?"),
        ("‘Free fall, add two plus three’", "add two plus three"),
        ("  HEY FREEFALL, open Firefox  ", "open Firefox"),
        ("“'Hey Freefall, open YouTube'”.", "open YouTube"),
        ("Hey, Free Fall: 'open Firefox'!", "open Firefox"),
        ("Freefall, Freefall, open Calculator", "open Calculator"),
        ("'open Calculator'", "open Calculator"),
        ("Tell me about Freefall.", "Tell me about Freefall."),
        ("Freefall's latest release", "Freefall's latest release"),
        ("Open the note named 'Freefall'", "Open the note named 'Freefall'"),
    ],
)
def test_pasted_command_dispatch_and_display(coordinator, pasted, expected):
    coordinator.submit(pasted)
    assert coordinator.launched[-1][0] == "action"
    assert coordinator.launched[-1][2] == expected
    assert coordinator.overlay.states[-1][1] == expected


@pytest.mark.parametrize(
    ("pasted", "expected"),
    [
        ('"Hey Freefall, type this: testing Freefall hands-free"', "type this: testing Freefall hands-free"),
        ("Hey Freefall, type this: 'stop listening'", "type this: 'stop listening'"),
        ("“Free Fall, dictate ‘Hey Freefall, cancel!’”", "dictate ‘Hey Freefall, cancel!’"),
        ("type this: “Hey Freefall”", "type this: “Hey Freefall”"),
        ("Hey Freefall, please insert text: Freefall.", "please insert text: Freefall."),
    ],
)
def test_pasted_dictation_preserves_payload_and_hides_text(coordinator, pasted, expected):
    coordinator.submit(pasted)
    assert coordinator.launched[-1][2] == expected
    assert coordinator.dictating
    assert coordinator.heard_command == ""
    assert coordinator.overlay.states[-1][1] == "Inserting dictated text"


def test_quoted_controls_dispatch_locally(coordinator):
    coordinator.submit("“Hey Freefall, pause listening”")
    assert coordinator.paused
    assert coordinator.launched == []
    coordinator.submit("'Free fall, cancel'")
    assert coordinator.overlay.states[-1][1] == "Stopped"
    assert coordinator.launched == []


@pytest.mark.parametrize("pasted", ["", "''", "“”", '‘ " " ’.', "Hey Freefall!", '"Free fall"', "Freefall, Freefall."])
def test_empty_pasted_requests_never_dispatch(coordinator, pasted):
    coordinator.submit(pasted)
    assert coordinator.launched == []
    assert coordinator.overlay.states[-1][0] == "error"
