"""Mocked tests for exact missing application lookup and scope transport."""

import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/local_actions.py"
spec = importlib.util.spec_from_file_location("app_resolution_local_actions", VOICE)
local = importlib.util.module_from_spec(spec)
spec.loader.exec_module(local)


class App:
    def __init__(self, name, *, shown=True, executable="app", success=True):
        self.name = name
        self.shown = shown
        self.executable = executable
        self.success = success
        self.launches = 0

    def get_name(self):
        return self.name

    def should_show(self):
        return self.shown

    def get_boolean(self, name):
        return False

    def get_executable(self):
        return self.executable

    def launch(self, files, context):
        self.launches += 1
        return self.success


@pytest.fixture
def installed(monkeypatch, tmp_path):
    entries = {}

    def add(desktop_id, app, *, safe=True):
        desktop = tmp_path / desktop_id
        desktop.touch()
        if not safe:
            desktop.chmod(0o666)
        entries[str(desktop)] = app
        return app

    api = SimpleNamespace(DesktopAppInfo=SimpleNamespace(new_from_filename=entries.__getitem__))
    monkeypatch.setattr(local, "APP_DIRS", (tmp_path,))
    monkeypatch.setattr(local, "gio", lambda: api)
    monkeypatch.setattr(local, "under_user_systemd", lambda: False)
    return add


def test_missing_action_has_canonical_name(installed):
    result = local.perform("Could you open the Music Mixer app please?")
    assert isinstance(result, local.MissingApp)
    assert result.name == "music mixer"
    assert result == "I couldn't find an installed app called music mixer."


@pytest.mark.parametrize(
    "desktop_id,app,safe",
    [
        ("org.example.hidden.desktop", App("Studio", shown=False), True),
        ("org.example.shell.desktop", App("Studio", executable="/usr/bin/bash"), True),
        ("studio.desktop", None, True),
        ("studio.desktop", App("Studio"), False),
    ],
)
def test_unavailable_exact_match_is_plain_failure(installed, desktop_id, app, safe):
    installed(desktop_id, app, safe=safe)
    result = local.launch_app("studio")
    assert type(result) is str
    assert "couldn't find" in result
    if app is not None:
        assert app.launches == 0


def test_existing_app_and_failed_launch_are_plain_results(installed):
    available = installed("available.desktop", App("Available"))
    failed = installed("failed.desktop", App("Failed", success=False))
    assert local.launch_app("available") == "Opened Available."
    result = local.launch_app("failed")
    assert type(result) is str
    assert result == "Could not open Failed."
    assert available.launches == failed.launches == 1


def test_ambiguous_installed_apps_are_plain_failure(installed):
    installed("org.example.one.desktop", App("Studio"))
    installed("org.example.two.desktop", App("Studio"))
    result = local.launch_app("studio")
    assert type(result) is str
    assert result.startswith("More than one app")


@pytest.mark.parametrize(
    "action,argument,reply,learnable",
    [
        ("app", "studio", {"missing_app": "studio", "text": str(local.MissingApp("studio"))}, True),
        ("app", "studio", {"missing_app": "other", "text": str(local.MissingApp("other"))}, False),
        ("app", "studio", {"missing_app": "studio", "text": "Could not open Studio."}, False),
        ("search", "studio", {"missing_app": "studio", "text": str(local.MissingApp("studio"))}, False),
        (
            "app",
            "studio and search",
            {"missing_app": "studio and search", "text": str(local.MissingApp("studio and search"))},
            False,
        ),
        ("app", "studio", str(local.MissingApp("studio")), False),
    ],
)
def test_scope_missing_app_response(monkeypatch, action, argument, reply, learnable):
    def run(argv, **kwargs):
        assert json.loads(kwargs["input"]) == {"action": action, "argument": argument}
        return subprocess.CompletedProcess(argv, 0, json.dumps(reply))

    monkeypatch.setattr(local.subprocess, "run", run)
    result = local.launch_in_scope(action, argument)
    assert isinstance(result, local.MissingApp) is learnable
    if learnable:
        assert result.name == argument


def test_scope_helper_serializes_missing_app(monkeypatch, installed):
    from contextlib import nullcontext
    from io import StringIO

    reply = StringIO()
    monkeypatch.setattr(local.sys, "stdin", StringIO(json.dumps({"action": "app", "argument": "studio"})))
    monkeypatch.setattr(local.sys, "stdout", SimpleNamespace(fileno=lambda: 1))
    monkeypatch.setattr(local.os, "dup", lambda _: 9)
    monkeypatch.setattr(local.os, "dup2", lambda *args: None)
    monkeypatch.setattr(local.os, "fdopen", lambda *args, **kwargs: nullcontext(reply))
    monkeypatch.setattr(local, "open", lambda *args: nullcontext(SimpleNamespace(fileno=lambda: 8)), raising=False)

    assert local.scope_launch() == 0
    assert json.loads(reply.getvalue()) == {"missing_app": "studio", "text": str(local.MissingApp("studio"))}
