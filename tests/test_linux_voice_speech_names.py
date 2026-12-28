"""Hermetic tests for local, opt-in voice application correction memory."""

import importlib
import json
from pathlib import Path
import stat

import pytest


@pytest.fixture
def names(monkeypatch, tmp_path):
    directory = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    monkeypatch.syspath_prepend(str(directory))
    state = tmp_path / "state"
    state.mkdir(mode=0o755)
    (state / "freefall").mkdir(mode=0o755)
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    return importlib.import_module("speech_names"), state / "freefall/voice-app-corrections.json"


def test_eligible_name_and_explicit_targets(names):
    module, destination = names
    key = module.key_for("Spot IF i")
    assert module.valid_key(key)
    assert module.key_for("spot  if i") == key
    assert module.target_for("spot if i") == "spotify"
    assert module.target_for("spot a fy") == "spotify"
    assert module.target_for("fire fox") == "firefox"
    assert module.target_for("vs code") == "vs code"
    assert module.target_for("web browser") == "browser"
    assert not module.target_for("probably spotify")
    assert not module.target_for("terminal")
    assert not module.target_for("youtube")
    assert module.recall(key) == ""
    assert not destination.exists()
    assert module.remember(key, "spotify")
    assert module.recall(module.key_for("Spot if i")) == "spotify"
    assert json.loads(destination.read_text()) == {key: "spotify"}
    assert "spot if i" not in destination.read_text()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600
    assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o755


@pytest.mark.parametrize(
    "unsafe",
    [
        "spotify",
        "vs code",
        "browser",
        "youtube",
        "terminal",
        "set tings",
        "open firefox",
        "delete data",
        "secret phrase",
        "my password",
        "abc 123",
        "one two",
        "/tmp/path",
        "site.com",
        "one two three four five",
        "hello\nthere",
        "firefox && command",
        "électron",
    ],
)
def test_ineligible_keys(names, unsafe):
    module, _ = names
    assert module.key_for(unsafe) == ""


def test_invalid_targets_and_malformed_storage(names):
    module, destination = names
    key = module.key_for("spatify")
    assert not module.remember(key, "terminal")
    assert not module.remember(key, "open spotify")
    assert not module.remember(key, "youtube")
    assert not module.remember("A" * 64, "spotify")
    assert not destination.exists()
    destination.write_text("{broken")
    destination.chmod(0o600)
    assert module.recall(key) == ""
    assert module.remember(key, "spotify")
    destination.write_text(json.dumps({key: "terminal"}))
    assert module.recall(key) == ""


def test_recency_cap_and_forget(names):
    module, destination = names
    keys = [f"{index:064x}" for index in range(65)]
    for key in keys[:64]:
        assert module.remember(key, "spotify")
    assert module.remember(keys[0], "firefox")
    assert module.remember(keys[64], "spotify")
    assert module.recall(keys[0]) == "firefox"
    assert module.recall(keys[1]) == ""
    assert len(json.loads(destination.read_text())) == 64
    other = destination.parent / "unrelated"
    other.write_text("preserved")
    assert module.forget()
    assert module.forget()
    assert not destination.exists()
    assert other.read_text() == "preserved"


def test_unsafe_file_and_directory_symlinks(names, tmp_path):
    module, destination = names
    key = module.key_for("spatify")
    unrelated = tmp_path / "unrelated"
    unrelated.write_text(json.dumps({key: "spotify"}))
    unrelated.chmod(0o600)
    destination.symlink_to(unrelated)
    assert module.recall(key) == ""
    assert not module.remember(key, "firefox")
    assert module.forget()
    assert json.loads(unrelated.read_text()) == {key: "spotify"}
    destination.parent.rmdir()
    destination.parent.symlink_to(tmp_path, target_is_directory=True)
    assert not module.remember(key, "firefox")
    assert not module.forget()
    assert unrelated.exists()


def test_world_readable_storage_is_ignored(names):
    module, destination = names
    key = module.key_for("spatify")
    destination.write_text(json.dumps({key: "spotify"}))
    destination.chmod(0o644)
    assert module.recall(key) == ""
    assert not module.remember(key, "firefox")
    assert stat.S_IMODE(destination.stat().st_mode) == 0o644
