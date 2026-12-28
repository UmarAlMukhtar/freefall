"""Exercise the hosted voice boundary without launching the native client."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("remembered_voice_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)


@pytest.fixture
def marker(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "hyprland")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-1")
    monkeypatch.delenv("FREEFALL_NO_RESTORE_TOKEN", raising=False)
    path = tmp_path / "freefall/voice-screen-enabled"
    path.parent.mkdir(mode=0o700)
    path.write_bytes(b"1\n")
    path.chmod(0o600)
    return path


def test_marker_valid(marker):
    assert hosted.remembered_screen_enabled()


@pytest.mark.parametrize("content", [b"", b"1", b"1\n\n", b"true\n"])
def test_marker_requires_exact_contents(marker, content):
    marker.write_bytes(content)
    assert not hosted.remembered_screen_enabled()


@pytest.mark.parametrize("mode", [0o644, 0o400, 0o700])
def test_marker_requires_owner_only_mode(marker, mode):
    marker.chmod(mode)
    assert not hosted.remembered_screen_enabled()


def test_marker_must_be_regular_not_symlink(marker):
    target = marker.with_name("other")
    marker.rename(target)
    marker.symlink_to(target)
    assert not hosted.remembered_screen_enabled()


def test_marker_must_have_one_hardlink(marker):
    marker.with_name("other").hardlink_to(marker)
    assert not hosted.remembered_screen_enabled()


@pytest.mark.parametrize("mode", [0o755, 0o770, 0o777])
def test_marker_parent_requires_owner_only_mode(marker, mode):
    marker.parent.chmod(mode)
    assert not hosted.remembered_screen_enabled()


def test_marker_parent_must_not_be_symlink(marker):
    parent = marker.parent
    target = parent.with_name("other")
    parent.rename(target)
    parent.symlink_to(target, target_is_directory=True)
    assert not hosted.remembered_screen_enabled()


@pytest.mark.parametrize(
    "name,value",
    [
        ("HYPRLAND_INSTANCE_SIGNATURE", ""),
        ("WAYLAND_DISPLAY", ""),
        ("FREEFALL_NO_RESTORE_TOKEN", "true"),
        ("FREEFALL_NO_RESTORE_TOKEN", "1"),
        ("FREEFALL_NO_RESTORE_TOKEN", " TRUE "),
    ],
)
def test_session_and_restore_opt_out(marker, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert not hosted.remembered_screen_enabled()


def test_relative_state_home_uses_home_fallback(marker, monkeypatch, tmp_path):
    fallback = tmp_path / ".local/state/freefall"
    fallback.mkdir(mode=0o700, parents=True)
    marker.rename(fallback / marker.name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    assert hosted.remembered_screen_enabled()


@pytest.fixture
def native(monkeypatch):
    calls, events, lines = [], [], []
    response = SimpleNamespace(returncode=0, stdout="say: Done.\n", poll=lambda: 0)

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {"FREEFALL_OWNER_TOKEN": "test-token", "FREEFALL_VOICE_PORTAL": "1"}

        def stop(self):
            pass

    def probe(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return SimpleNamespace(
            returncode=0,
            stdout="\n".join(
                [
                    hosted.prompt.BRAIN_VERIFIED,
                    hosted.prompt.HOSTED_TO + "OpenAI (planner)",
                    hosted.prompt.NO_SCREEN_SENT,
                ]
            ),
        )

    def launch(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        return response

    def output(proc, callback):
        for line in lines:
            callback(line, 0)
        return response.stdout, "\n".join(lines)

    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.prompt, "accepted_recipients", lambda path: {"OpenAI"})
    monkeypatch.setattr(hosted.subprocess, "run", probe)
    monkeypatch.setattr(hosted.subprocess, "Popen", launch)
    monkeypatch.setattr(hosted.prompt, "client_output", output)
    monkeypatch.setattr(hosted, "emit", lambda *args: events.append(args))
    return SimpleNamespace(calls=calls, events=events, lines=lines, response=response)


@pytest.mark.parametrize("target", ["", "pid:42"])
def test_shared_requests_keep_probe_unprivileged_and_text_unchanged(marker, native, target):
    request = "Literal user text --private --shared-app"
    native.lines.extend(["Freefall voice screen: choose", "Freefall voice screen: remembered"])
    assert hosted.ask_screen(request, target) == "Done."
    (probe, probe_env), (argv, env) = native.calls
    assert "--text" not in probe
    assert "FREEFALL_NO_RESTORE_TOKEN" not in probe_env
    assert "FREEFALL_VOICE_PORTAL" not in probe_env
    assert env["FREEFALL_VOICE_PORTAL"] == "1"
    assert "FREEFALL_NO_RESTORE_TOKEN" not in env
    assert argv[argv.index("--text") + 1] == request
    assert argv[argv.index("--seconds") + 1] == str(hosted.prompt.SECONDS)
    assert "--private" not in argv
    if target:
        assert argv[-4:] == ["--mode", "background", "--shared-app", target]
    else:
        assert "--mode" not in argv
        assert "--shared-app" not in argv
    assert any(
        "Full display goes to ChatGPT" in event[1] and "Remember this choice for future requests" in event[2]
        for event in native.events
    )


def test_restore_has_no_picker_or_shortcut_instruction_without_actual_prompt(marker, native):
    native.lines.extend(["Freefall voice screen: restoring", "prefix Freefall voice screen: choose"])
    assert hosted.ask_screen("Press two", "pid:42") == "Done."
    assert any(event[1] == "Restoring screen sharing" for event in native.events)
    assert not any("Choose" in event[2] or "Super+Shift" in event[2] for event in native.events)


def test_one_time_and_actual_stop_prompt_are_relayed(marker, native):
    native.lines.extend(
        [
            "Freefall voice screen: choose",
            "Freefall voice screen: once",
            "Your desktop did not say which keys stop Freefall. Press your stop shortcut once now to "
            "confirm it (waiting 30 s). On Hyprland, bind keys to the global shortcut ai.freefall.app:freefall-stop.",
            hosted.prompt.STOP_CONFIRMED,
        ]
    )
    assert hosted.ask_screen("Press two", "pid:42") == "Done."
    assert any("this request only" in event[1] for event in native.events)
    assert any("Press Super+Shift+F11 now" in event[2] for event in native.events)
    assert any(event[1] == "Working in the selected app" for event in native.events)


def test_decline_reports_monitor_unavailable(marker, native):
    native.lines.append("Freefall voice screen: choose")
    native.response.returncode = 1
    native.response.stdout = ""
    with pytest.raises(hosted.ScreenRunError, match="couldn't confirm a sharing grant") as error:
        hosted.ask_screen("What is on my screen?")
    assert error.value.stage == "picker_unconfirmed"
    assert "declined or unavailable" in error.value.detail


def test_unavailable_native_reports_failure(marker, native):
    native.response.returncode = 1
    native.response.stdout = ""
    with pytest.raises(hosted.ScreenRunError, match="ended without reporting its stage") as error:
        hosted.ask_screen("Press two", "pid:42")
    assert error.value.stage == "screen_stage_unknown"
    assert "Check the app" in error.value.detail


def test_disabled_marker_uses_private_app_and_removes_inherited_env(marker, native):
    marker.unlink()
    assert hosted.ask_screen("Press two", "pid:42") == "Done."
    (probe, probe_env), (argv, env) = native.calls
    assert "FREEFALL_VOICE_PORTAL" not in probe_env
    assert "FREEFALL_VOICE_PORTAL" not in env
    assert argv[-4:] == ["--mode", "background", "--private", "pid:42"]
    assert any(event[1] == "Share the app window" for event in native.events)


@pytest.mark.parametrize("target", ["", "pid:42"])
def test_unopted_hyprland_voice_does_not_reuse_manual_token(marker, native, target):
    marker.unlink()
    assert hosted.ask_screen("Request", target) == "Done."
    (_, probe_env), (argv, env) = native.calls
    assert "FREEFALL_NO_RESTORE_TOKEN" not in probe_env
    assert env["FREEFALL_NO_RESTORE_TOKEN"] == "1"
    assert "--shared-app" not in argv


def test_non_hyprland_voice_keeps_existing_restore_policy(marker, native, monkeypatch):
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE")
    assert hosted.ask_screen("Question") == "Done."
    (_, probe_env), (_, env) = native.calls
    assert "FREEFALL_NO_RESTORE_TOKEN" not in probe_env
    assert "FREEFALL_NO_RESTORE_TOKEN" not in env
