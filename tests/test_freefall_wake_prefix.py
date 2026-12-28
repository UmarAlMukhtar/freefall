"""Wake-name removal must preserve the contents of a spoken command."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
_spec = spec_from_file_location("freefall_voice_listener", SOURCE)
listener = module_from_spec(_spec)
_spec.loader.exec_module(listener)


@pytest.mark.parametrize(
    ("speech", "expected"),
    [
        ("Hey Freefall type this: testing Freefall hands-free", "type this: testing Freefall hands-free"),
        ("Background conversation. Hey Freefall, calculate two plus three", "calculate two plus three"),
        ("Free fall, Freefall, HEY FREE FALL, tell me the time", "tell me the time"),
        ("Hey Freefall, Freefall.", ""),
        ("Hey Freefall, tell me about Freefall", "tell me about Freefall"),
        ("Three falls can make a person dizzy", None),
        ("Freefall", ""),
    ],
)
def test_initial_wake_strips_prefix_without_removing_command_mentions(speech, expected):
    assert listener.command_after_wake(speech) == expected


@pytest.mark.parametrize(
    ("speech", "expected"),
    [
        ("type this: testing Freefall speaker", None),
        ("what does Freefall mean", None),
        ("Hey Freefall type this: testing Freefall speaker", "type this: testing Freefall speaker"),
        ("Freefall, Free fall, stop listening", "stop listening"),
        ("  Hey Freefall. ", ""),
        ("hello", None),
    ],
)
def test_confirmed_followup_only_strips_a_leading_name(speech, expected):
    assert listener.command_after_wake(speech, leading_only=True) == expected
