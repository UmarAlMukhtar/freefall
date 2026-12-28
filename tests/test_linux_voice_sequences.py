"""Bounded sequence dispatch using mocked local and hosted handlers."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("voice_sequences", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def route(monkeypatch):
    local, hosted, events = [], [], []

    def perform(command):
        local.append(command)
        return "Completed."

    monkeypatch.setattr(action.dictation, "insert", lambda *_: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: None)
    monkeypatch.setattr(action.point, "matches", lambda *_: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.local_actions, "perform", perform)
    monkeypatch.setattr(action, "hosted", lambda command, callback, **kw: hosted.append(command))

    def run(command, **context):
        action.dispatch(command, lambda *args, **kwargs: events.append(args), **context)
        return local, hosted, events

    return run


def test_validated_five_step_sequence(route):
    local, hosted, events = route(
        "Open calculator, then focus Spotify, then set volume to forty percent, "
        "then set brightness to 70 percent, and then open Files."
    )
    assert local == [
        "open calculator",
        "focus spotify",
        "set volume to 40 percent",
        "set brightness to 70 percent",
        "open files",
    ]
    assert not hosted
    assert [event[1] for event in events[:-1]] == [f"Running action {i} of 5" for i in range(1, 6)]
    assert events[-1][0] == "done"


@pytest.mark.parametrize(
    "command",
    [
        "set volume to 40 percent then open Firefox then set brightness to 5 percent",
        "set volume to 40 percent then open Files then open unknown app",
        "set volume to 40 percent then open Files then open Firefox then open Spotify "
        "then open Calculator then open editor",
        "open Calculator and then set volume to 40 percent then type secret text",
        "open Calculator and then set volume to 40 percent then delete all files",
    ],
)
def test_preflight_rejects_incomplete_sequences(route, command):
    local, hosted, events = route(command)
    assert not local and not hosted
    assert events[-1][0] == "error"


def test_in_application_goal_uses_hosted_original_request(route):
    command = "Open Files and show me only the oldest items"
    local, hosted, _ = route(command)
    assert not local
    assert hosted == [command]


def test_private_correction_scope_cannot_invoke_hosted_app_goal(route):
    local, hosted, events = route("Switch to Files then show me only the oldest items", _local_only=True)
    assert not local and not hosted
    assert events[-1][0] == "error"


def test_runtime_failure_stops_remaining_steps(route, monkeypatch):
    attempted = []

    def perform(command):
        attempted.append(command)
        return "Could not focus that application." if command == "focus spotify" else "Completed."

    monkeypatch.setattr(action.local_actions, "perform", perform)
    _, hosted, events = route("Open Calculator, then focus Spotify, then set volume to 40 percent")
    assert attempted == ["open calculator", "focus spotify"]
    assert not hosted
    assert events[-1] == ("error", "Could not focus that application.", "Completed.")


@pytest.mark.parametrize(
    "command,answer",
    [
        ("What time is it?", "It's 1:14 PM."),
        ("what is the time", "It's 1:14 PM."),
        ("Tell me the time.", "It's 1:14 PM."),
        ("current time", "It's 1:14 PM."),
        ("time", "It's 1:14 PM."),
        ("What is the date?", "Today is Wednesday, 23 December 2026."),
        ("What's the date?", "Today is Wednesday, 23 December 2026."),
        ("what day is it", "Today is Wednesday, 23 December 2026."),
        ("what is today's date", "Today is Wednesday, 23 December 2026."),
        ("today's date", "Today is Wednesday, 23 December 2026."),
        ("date", "Today is Wednesday, 23 December 2026."),
    ],
)
def test_pure_time_or_date_fast_path(route, monkeypatch, command, answer):
    from datetime import datetime

    class FixedClock:
        @classmethod
        def now(cls):
            return datetime(2026, 12, 23, 13, 14)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected slow handler for an exact time or date question")

    monkeypatch.setattr(action.local_actions, "datetime", FixedClock)
    monkeypatch.setattr(action.point, "matches", forbidden)
    monkeypatch.setattr(action.calculator, "calculate", forbidden)
    local, hosted, events = route(command)
    assert not local and not hosted
    assert action.local_actions.time_or_date(command) == answer
    assert events == [("done", answer)]


def test_time_fast_path_does_not_intercept_dictation(route, monkeypatch):
    calls = []
    monkeypatch.setattr(action.dictation, "insert", lambda text: calls.append(text) or "Text inserted.")
    local, hosted, events = route("Type what time is it")
    assert not local and not hosted
    assert calls == ["dictate what time is it"]
    assert events == [("done", "Text inserted.")]


def test_time_fast_path_does_not_interpret_unrelated_question(route):
    local, hosted, _ = route("What time is it in Tokyo?")
    assert local == ["What time is it in Tokyo?"] and not hosted
