"""Regression tests for tentative speech display and single-use workers."""

from types import SimpleNamespace
import io

import pytest
import test_voice_coordinator as fixtures

coordinator = fixtures.coordinator
voice = fixtures.voice


def test_partial_only_updates_preview(coordinator):
    c = coordinator
    previews = []
    c.overlay.preview = previews.append
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": "Open Calculator"})
    assert previews == ["Open Calculator"]
    assert not c.launched
    c.listener_event({"event": "thinking"})
    c.listener_event({"event": "partial", "text": "Open Firefox"})
    assert previews == ["Open Calculator"]


@pytest.mark.parametrize("text", ["Type my message", "Please dictate this", "What's my password?", "Show me the PIN"])
def test_private_partial_clears_preview(coordinator, text):
    c = coordinator
    previews = []
    c.overlay.preview = previews.append
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "partial", "text": text})
    assert previews == [""]
    assert not c.launched


def test_unmatched_preview_token_ignored(coordinator):
    c = coordinator
    previews = []
    c.overlay.preview = previews.append
    c.followup_token = 21
    c.listener_event({"event": "wake", "token": 21})
    c.listener_event({"event": "partial", "token": 22, "text": "Open Calculator"})
    c.listener_event({"event": "partial", "text": "Open Calculator"})
    assert previews == []


def test_worker_consumed_once(coordinator, monkeypatch):
    c = coordinator

    class Request(io.StringIO):
        def close(self):
            pass

    warm = SimpleNamespace(stdin=Request(), stdout=io.StringIO(), poll=lambda: None)
    cold = SimpleNamespace(stdin=Request(), stdout=io.StringIO())
    c.standby = warm
    c.standby_env = c.action_environment()
    c.popen = lambda *args, **kwargs: cold
    c.launch = voice.Coordinator.launch.__get__(c)
    monkeypatch.setattr(voice.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    c.launch("action", [], "time")
    assert c.action is warm
    assert c.standby is None
    c.launch("action", [], "time")
    assert c.action is cold


def test_start_paused_never_launches_microphone_or_standby(monkeypatch):
    monkeypatch.setenv("FREEFALL_START_PAUSED", "1")
    popen_calls = []
    c = voice.Coordinator(
        fixtures.Glib(),
        fixtures.Overlay,
        voice.Path("/fake/root"),
        lock_check=lambda: False,
        popen=lambda *args, **kwargs: popen_calls.append(args),
    )
    c.start()
    c.start_listener()
    c.refresh_standby()
    assert c.state == "paused"
    assert c.paused and not c.listener_ready
    assert c.listener is None and c.standby is None
    assert not popen_calls


@pytest.mark.parametrize("event", ["pause", "close"])
def test_standby_is_terminated_and_closed(coordinator, monkeypatch, event):
    c = coordinator
    stopped = []
    process = SimpleNamespace(stdin=io.StringIO(), stdout=io.StringIO())
    c.standby = process
    c.standby_env = c.action_environment()
    monkeypatch.setattr(voice, "terminate", lambda proc, **kwargs: stopped.append(proc))
    getattr(c, event)()
    assert process in stopped
    assert process.stdin.closed and process.stdout.closed
    assert c.standby is None and c.standby_env is None
