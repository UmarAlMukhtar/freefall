"""Screen error feedback uses attested client stages and redacts diagnostics."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.syspath_prepend(str(VOICE))
    spec = importlib.util.spec_from_file_location("screen_failure_hosted", VOICE / "hosted.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def native(hosted, monkeypatch):
    native = SimpleNamespace(stderr=[], stdout="", events=[], returncode=1)

    class Brain:
        port = 8123

        def __init__(self, _python):
            pass

        def start(self):
            return False

        def client_env(self):
            return {}

        def stop(self):
            pass

    native.poll = lambda: native.returncode

    def output(process, callback):
        assert process is native
        for line in native.stderr:
            callback(line, 0.0)
        return native.stdout, "\n".join(native.stderr)

    monkeypatch.setattr(hosted, "remembered_screen_enabled", lambda: True)
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted, "emit", lambda *args, **kwargs: native.events.append((args, kwargs)))
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.prompt, "recipients_from_probe", lambda _text: [])
    monkeypatch.setattr(hosted.prompt, "local_backend", lambda: True)
    monkeypatch.setattr(hosted.prompt, "client_output", output)
    monkeypatch.setattr(hosted.subprocess, "run", lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=""))
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *_a, **_k: native)
    return native


def test_grant_then_client_exit_reports_grant_without_leaking_output(hosted, native):
    native.stderr = ["Freefall voice screen: remembered", "error: sensitive provider text"]
    native.stdout = "say: private model answer"
    with pytest.raises(hosted.ScreenRunError, match="Screen sharing was granted") as error:
        hosted.ask_screen("Find the control", "pid:42")
    assert error.value.stage == "screen_granted"
    assert "Check the app" in error.value.detail
    assert "private" not in str(error.value) + error.value.detail
    assert "sensitive" not in str(error.value) + error.value.detail


@pytest.mark.parametrize(
    ("lines", "stage"),
    [
        ([], "screen_stage_unknown"),
        (["error: stop shortcut confirmed"], "screen_stage_unknown"),
        (["stop shortcut confirmed"], "stop_confirmed_only"),
        (["Freefall voice screen: once", "stop shortcut confirmed"], "granted_stop_confirmed"),
        (["Freefall voice screen: restoring"], "restore_unconfirmed"),
    ],
)
def test_failures_distinguish_native_stages(hosted, native, lines, stage):
    native.stderr = lines
    with pytest.raises(hosted.ScreenRunError) as error:
        hosted.ask_screen("Find the control", "pid:42")
    assert error.value.stage == stage
    assert "denied" not in str(error.value)
    assert "Check the app" in error.value.detail


def test_stop_prompt_exit_is_distinct_from_grant_denial(hosted, native):
    native.stderr = [
        "Freefall voice screen: once",
        "Your desktop did not say which keys stop Freefall. Press your stop shortcut once now to "
        "confirm it (waiting 30 s). On Hyprland, bind keys to the global shortcut ai.freefall.app:freefall-stop.",
    ]
    with pytest.raises(hosted.ScreenRunError, match="during stop-shortcut confirmation") as error:
        hosted.ask_screen("Find the control", "pid:42")
    assert error.value.stage == "granted_stop_waiting"


@pytest.mark.parametrize(
    ("stdout", "reported"),
    [
        ("c_000000000001 ok=true raw detail\nsay: model text", True),
        ("say: model text\nc_000000000001 ok=true raw detail", False),
    ],
)
def test_pending_effects_only_use_native_command_receipts(hosted, native, stdout, reported):
    native.stdout = stdout
    with pytest.raises(hosted.ScreenRunError) as error:
        hosted.ask_screen("Find the control", "pid:42")
    assert ("reported an action" in error.value.detail) is reported
    assert "raw detail" not in str(error.value) + error.value.detail


@pytest.mark.parametrize(
    ("stdout", "stderr", "message"),
    [
        ("", ["Freefall input interrupted"], "Stopped"),
        ("first capture sent no frame", [], "could not capture"),
        ("", ["the stop shortcut was not pressed within 30 s"], "Shortcut not confirmed"),
    ],
)
def test_preserves_specific_capture_and_stop_errors(hosted, native, stdout, stderr, message):
    native.stdout = stdout
    native.stderr = stderr
    with pytest.raises(hosted.RequestError, match=message) as error:
        hosted.ask_screen("Find the control", "pid:42")
    assert not isinstance(error.value, hosted.ScreenRunError)
