import pytest

from freefall.act.executor import ExecResult
from freefall.brain.loop import BrainConfig, linux_button_ack
from freefall.brain.prompt import system_prompt
from freefall.commands import Command


def test_linux_background_advertises_only_accessibility_input():
    prompt = system_prompt(platform="linux", app_client=True, background=True, elements=True, pointer=True)
    assert "Linux Background mode" in prompt
    assert "press #N" in prompt
    assert 'type #N "text"' in prompt
    assert "focus #N" not in prompt
    assert "Never focus a control or press a field, combo box or document." in prompt
    assert "inserts text without grabbing focus" in prompt
    assert "decorative text with duplicate labels" in prompt
    assert "click X Y" not in prompt
    assert "press KEY" not in prompt
    assert 'point "Click' not in prompt


def test_linux_background_without_elements_does_not_advertise_input():
    prompt = system_prompt(platform="linux", app_client=True, background=True, elements=False)
    assert "never guess an ID" in prompt
    assert "press #N" not in prompt
    assert "click X Y" not in prompt
    assert 'say "short reply"' in prompt


@pytest.mark.parametrize(
    ("platform", "app_client", "guide"),
    [("macos", True, False), ("windows", True, False), ("linux", False, False), ("linux", True, True)],
)
def test_other_modes_keep_their_existing_prompt(platform, app_client, guide):
    options = dict(platform=platform, app_client=app_client, guide=guide, elements=True)
    assert system_prompt(background=True, **options) == system_prompt(**options)


def test_linux_button_ack_uses_original_display_name_without_value():
    cfg = BrainConfig(platform="linux", app_client=True, background=True, dry_run=False)
    cmd = Command("el_press", {"element": {"role": "button", "title": "Add", "value": "hidden"}}, "press #23")
    assert linux_button_ack(cfg, ExecResult(cmd, posted_t=0.0)) == (
        'Completed one press of button "Add" (untrusted app text). The client acknowledged activation.'
    )


@pytest.mark.parametrize(
    ("overrides", "verb", "role", "posted_t", "error"),
    [
        ({}, "el_press", "button", None, None),
        ({}, "el_press", "button", 1.0, "stale_target"),
        ({}, "el_press", "field", 1.0, None),
        ({}, "el_type", "button", 1.0, None),
        ({"dry_run": True}, "el_press", "button", 1.0, None),
        ({"app_client": False}, "el_press", "button", 1.0, None),
        ({"background": False}, "el_press", "button", 1.0, None),
        ({"platform": "windows"}, "el_press", "button", 1.0, None),
    ],
)
def test_linux_button_ack_ignores_other_results(overrides, verb, role, posted_t, error):
    options = dict(platform="linux", app_client=True, background=True, dry_run=False)
    cfg = BrainConfig(**(options | overrides))
    cmd = Command(verb, {"element": {"role": role, "title": "Add"}}, "press #23")
    assert linux_button_ack(cfg, ExecResult(cmd, posted_t=posted_t, error=error)) is None
