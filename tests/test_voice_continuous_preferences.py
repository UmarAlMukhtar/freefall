"""Regression checks for continuous follow-up and action countdown preferences."""

import importlib.util
import json
from pathlib import Path

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
SPEC = importlib.util.spec_from_file_location("continuous_followup_preferences", VOICE / "preferences.py")
assert SPEC is not None and SPEC.loader is not None
preferences = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preferences)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))


def test_legacy_preferences_keep_timed_followups():
    directory = preferences.config_dir()
    directory.mkdir(mode=0o700)
    path = directory / preferences.FILENAME
    path.write_text(json.dumps({"version": 1, "followup_seconds": 7}))
    path.chmod(0o600)

    settings = preferences.load()
    assert settings["continuous_followup"] is False
    assert settings["action_countdown"] is False
    assert settings["followup_seconds"] == 7


def test_continuous_setting_round_trips_without_overwriting_other_preferences():
    existing = preferences.save(
        {
            "response_speed": "quick",
            "pointer_speed": "slow",
            "followup_seconds": 8,
            "reviewed_gestures": True,
            "instructions": "Use short answers.",
        }
    )
    preferences.save({**preferences.load(), "continuous_followup": True})
    assert preferences.load() == {**existing, "continuous_followup": True}

    preferences.save({**preferences.load(), "continuous_followup": False})
    assert preferences.load() == existing


def test_countdown_round_trips_independently_of_continuous_followups():
    existing = preferences.save({"continuous_followup": True, "reviewed_gestures": True, "followup_seconds": 8})
    preferences.save({**preferences.load(), "action_countdown": True})
    assert preferences.load() == {**existing, "action_countdown": True}

    preferences.save({**preferences.load(), "action_countdown": False})
    assert preferences.load() == existing


@pytest.mark.parametrize("key", ["action_countdown", "continuous_followup"])
@pytest.mark.parametrize("invalid", [0, 1, "true", None])
def test_settings_require_booleans(key, invalid):
    existing = preferences.save({key: True})
    with pytest.raises(ValueError, match=key):
        preferences.save({**existing, key: invalid})
    assert preferences.load() == existing
