"""Voice-only screen controls keep opt-in and manual grants separate."""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest


LAUNCHER = Path(__file__).resolve().parents[1] / "clients/linux/packaging/freefall-fedora"


@pytest.fixture
def launcher(tmp_path):
    state_home = tmp_path / "state"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    systemctl = fake_bin / "systemctl"
    systemctl.write_text(
        """#!/bin/sh
printf '%s\\n' "$*" >> "$CALLS"
case "$2" in
    is-active) exit "${ACTIVE_EXIT:-3}" ;;
    stop) exit "${STOP_EXIT:-0}" ;;
esac
"""
    )
    systemctl.chmod(0o755)
    calls = tmp_path / "calls"
    env = dict(
        os.environ,
        HOME=str(tmp_path),
        XDG_STATE_HOME=str(state_home),
        XDG_RUNTIME_DIR=str(runtime),
        PATH=f"{fake_bin}:/usr/bin:/bin",
        CALLS=str(calls),
        ACTIVE_EXIT="3",
        STOP_EXIT="0",
    )

    def run(command, **overrides):
        return subprocess.run(
            ["/bin/sh", str(LAUNCHER), command],
            capture_output=True,
            text=True,
            env=dict(env, **overrides),
        )

    return run, state_home / "freefall", runtime, calls


def test_remember_and_status_do_not_grant_permission(launcher):
    run, directory, _, calls = launcher
    config = directory.parents[1] / ".config/freefall/backend.env"
    config.parent.mkdir(parents=True)
    config.write_text("FREEFALL_ASSISTANT_BACKEND=chatgpt\n")
    config.chmod(0o600)
    assert "disabled" in run("screen-status").stdout
    assert not directory.exists()
    result = run("remember-screen")
    assert result.returncode == 0
    assert "entire selected display with ChatGPT" in result.stdout
    assert "Remember this choice for future requests" in result.stdout
    assert "accessibility and actions" in result.stdout
    marker = directory / "voice-screen-enabled"
    assert marker.read_bytes() == b"1\n"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert run("remember-screen").returncode == 0
    assert "Awaiting" in run("screen-status").stdout
    assert not calls.exists()
    token = directory / "voice-screencast-restore-token"
    token.write_text("private-token")
    token.chmod(0o600)
    status = run("screen-status").stdout
    assert "token saved" in status
    assert "must still accept" in status
    assert "private-token" not in status


@pytest.mark.parametrize("muted", [True, False])
def test_forget_stops_before_clearing_and_respects_listening_intent(launcher, muted):
    run, directory, runtime, calls = launcher
    assert run("remember-screen").returncode == 0
    voice = directory / "voice-screencast-restore-token"
    manual = directory / "screencast-restore-token"
    for path in (voice, manual):
        path.write_text(path.name)
        path.chmod(0o600)

    (runtime / "freefall-voice-state.json").write_text(json.dumps({"muted": muted}))
    result = run("forget-screen", ACTIVE_EXIT="0")
    assert result.returncode == 0
    expected = [
        "--user is-active --quiet freefall-voice.service",
        "--user stop freefall-voice.service",
    ]
    if not muted:
        expected.append("--user start freefall-voice.service")
    assert calls.read_text().splitlines() == expected
    assert not voice.exists()
    assert not (directory / "voice-screen-enabled").exists()
    assert manual.read_text() == manual.name
    assert "Manual screen mode" in result.stdout


def test_forget_aborts_if_service_cannot_be_stopped(launcher):
    run, directory, _, _ = launcher
    assert run("remember-screen").returncode == 0
    assert run("forget-screen", STOP_EXIT="1").returncode != 0
    assert (directory / "voice-screen-enabled").exists()


def test_remember_refuses_symlink_marker(launcher, tmp_path):
    run, directory, _, _ = launcher
    directory.mkdir(mode=0o700, parents=True)
    target = tmp_path / "unrelated"
    target.write_text("unchanged")
    (directory / "voice-screen-enabled").symlink_to(target)
    assert run("remember-screen").returncode != 0
    assert "disabled" in run("screen-status").stdout
    assert target.read_text() == "unchanged"


def test_relative_xdg_state_home_uses_home(launcher, tmp_path):
    run, directory, _, _ = launcher
    assert run("remember-screen", XDG_STATE_HOME="relative").returncode == 0
    assert (tmp_path / ".local/state/freefall/voice-screen-enabled").read_bytes() == b"1\n"
    assert not directory.exists()


@pytest.mark.parametrize("mode", [0o750, 0o755])
def test_remember_tightens_existing_user_directory(launcher, mode):
    run, directory, _, _ = launcher
    directory.mkdir(parents=True)
    directory.chmod(mode)
    assert run("remember-screen").returncode == 0
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700


@pytest.mark.parametrize("mode", [0o770, 0o777])
def test_remember_rejects_writable_directory(launcher, mode):
    run, directory, _, _ = launcher
    directory.mkdir(parents=True)
    directory.chmod(mode)
    assert run("remember-screen").returncode != 0
    assert stat.S_IMODE(directory.stat().st_mode) == mode
    assert not (directory / "voice-screen-enabled").exists()


def test_local_disclosure_and_invalid_config(launcher, tmp_path):
    run, directory, _, calls = launcher
    config = tmp_path / ".config/freefall/backend.env"
    # A missing backend configuration must not cause hosted disclosure.
    result = run("remember-screen")
    assert result.returncode == 0
    assert "entire selected display on this computer" in result.stdout
    assert "ChatGPT" not in result.stdout
    assert "local model on this computer" in run("screen-status").stdout
    assert (directory / "voice-screen-enabled").read_bytes() == b"1\n"
    (directory / "voice-screen-enabled").unlink()
    directory.rmdir()
    config.parent.mkdir(parents=True)
    config.write_text("FREEFALL_ASSISTANT_BACKEND=invalid\n")
    config.chmod(0o600)
    assert run("remember-screen").returncode != 0
    assert not directory.exists()
    config.write_text("FREEFALL_ASSISTANT_BACKEND=local\n")
    result = run("remember-screen")
    assert result.returncode == 0
    assert "entire selected display on this computer" in result.stdout
    assert "ChatGPT" not in result.stdout
    assert "local model on this computer" in run("screen-status").stdout
    assert not calls.exists()
