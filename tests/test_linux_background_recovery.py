import pytest

from freefall.server.dispatch import (
    LINUX_BACKGROUND_INPUT_REFUSAL,
    MAX_RECOVERIES,
    linux_background_recovery,
    recoverable,
)


@pytest.mark.parametrize("verdict", ["allow", "confirm"])
def test_linux_background_can_retry_the_exact_no_input_refusal(verdict):
    hint = linux_background_recovery(
        LINUX_BACKGROUND_INPUT_REFUSAL, "background", "linux", verdict, MAX_RECOVERIES - 1
    )
    assert "latest element table" in hint
    assert "press #N" in hint
    assert "first unfinished step" in hint
    assert "duplicate text labels" in hint
    assert "focus #N" not in hint


@pytest.mark.parametrize(
    ("error", "mode", "platform", "verdict", "recoveries"),
    [
        ("bad_command: the action was refused", "background", "linux", "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL + ".", "background", "linux", "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "drive", "linux", "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "dry-run", "linux", "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "background", "windows", "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "background", None, "allow", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "background", "linux", "deny", 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "background", "linux", None, 0),
        (LINUX_BACKGROUND_INPUT_REFUSAL, "background", "linux", "allow", MAX_RECOVERIES),
    ],
)
def test_linux_background_recovery_requires_an_eligible_refusal(error, mode, platform, verdict, recoveries):
    assert linux_background_recovery(error, mode, platform, verdict, recoveries) is None


def test_linux_background_generic_hints_match_available_controls():
    focus = "background_focus: focusing the element would bring its app to the front"
    assert "type #N" in recoverable(focus, "background", "linux")
    assert "Drive" not in recoverable(focus, "background", "linux")
    assert "Drive" in recoverable(focus, "background", "macos")
    assert "share the app" in recoverable("no_target_app", "background", "linux")
    assert 'open "App name"' in recoverable("no_target_app", "background")
    assert 'open "App name"' in recoverable("no_target_app", "dry-run", "linux")
