"""The microphone watchdog must recover without reopening a paused or locked microphone."""

import json
import stat
from pathlib import Path
from unittest.mock import Mock

import pytest

from test_voice_coordinator import Glib, Overlay, voice


@pytest.fixture
def coordinator(monkeypatch):
    c = voice.Coordinator(Glib(), Overlay, Path("/fake/root"), lock_check=lambda: False)
    c.listener = object()
    c.listener_ready = True

    def launch(kind, argv, request=None):
        process = object()
        setattr(c, kind, process)
        return process

    c.launch = launch
    monkeypatch.setattr(voice, "terminate", lambda process, **kwargs: None)
    return c


def test_recording_error_releases_recorder_and_backoff_resets_on_ready(coordinator):
    c = coordinator
    c.retry_delay = 16
    c.listener_event({"event": "ready"})
    assert c.retry_delay == 1
    c.listener_event({"event": "recording_error"})
    assert c.listener is None
    assert not c.listener_ready
    assert c.retry_delay == 2
    c.resume()
    assert c.listener is not None


def test_stale_heartbeat_reconnects(coordinator, monkeypatch):
    c = coordinator
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    c.lock_pending = c.device_pending = True
    c.listener_event({"event": "heartbeat"})
    c.tick()
    assert c.listener is not None
    monkeypatch.setattr(voice.time, "monotonic", lambda: 141.0)
    c.tick()
    assert c.listener is None
    assert c.retry_at == 142.0
    monkeypatch.setattr(voice.time, "monotonic", lambda: 143.0)
    c.tick()
    assert c.listener is not None


def test_device_changes_reconnect_without_unpausing(coordinator):
    c = coordinator
    first = c.listener
    c.apply_device(("mic-a", False, True))
    c.apply_device(("mic-b", False, True))
    assert c.listener is not first
    c.pause()
    c.apply_device(("mic-c", False, True))
    assert c.listener is None
    c.resume()
    c.apply_lock(True)
    c.apply_device(("mic-d", False, True))
    assert c.listener is None


def test_no_mic_and_muted_are_visible(coordinator):
    c = coordinator
    c.apply_device(("sink.monitor", False, False))
    assert c.listener is None
    assert c.overlay.states[-1][1] == "No microphone available"
    c.apply_device(("mic", True, True))
    assert c.overlay.states[-1][1] == "Microphone muted"
    c.apply_device(("mic", False, True))
    c.listener_event({"event": "ready"})
    assert c.overlay.states[-1][0] == "ready"


def test_metadata_uses_only_default_real_source(monkeypatch):
    def run(argv, **_kwargs):
        data = (
            {"default_source_name": "mic"}
            if argv[-1] == "info"
            else [
                {"name": "sink.monitor", "mute": False, "monitor_of_sink": 1},
                {"name": "mic", "mute": True, "monitor_of_sink": None},
            ]
        )
        return Mock(stdout=json.dumps(data))

    monkeypatch.setattr(voice.subprocess, "run", run)
    assert voice.default_microphone() == ("mic", True, True)


def test_status_is_private_and_only_contains_lifecycle_metadata(coordinator, tmp_path):
    c = coordinator
    c.status_path = tmp_path / "freefall-voice-state.json"
    c.apply_device(("sensitive-source-name", False, True))
    assert json.loads(c.status_path.read_text()) == {
        "state": "ready",
        "muted": False,
        "heartbeat": None,
    }
    assert stat.S_IMODE(c.status_path.stat().st_mode) == 0o600
    c.listener_event({"event": "heartbeat"})
    c.listener_event({"event": "wake"})
    status = json.loads(c.status_path.read_text())
    assert status["heartbeat"] > 0
    assert status["state"] == "listening"
    c.pause()
    assert json.loads(c.status_path.read_text())["state"] == "paused"
    c.close()
    assert not c.status_path.exists()


def test_silent_input_has_distinct_diagnostic_without_reconnecting(coordinator, tmp_path):
    c = coordinator
    c.status_path = tmp_path / "freefall-voice-state.json"
    listener = c.listener
    c.listener_event({"event": "signal_lost"})
    assert c.overlay.states[-1] == (
        "error",
        "No microphone signal",
        "Check your headset or switch the input in Sound settings.",
    )
    assert json.loads(c.status_path.read_text())["state"] == "silent"
    c.listener_event({"event": "heartbeat"})
    assert json.loads(c.status_path.read_text())["state"] == "silent"
    assert c.listener is listener
    c.listener_event({"event": "signal_restored"})
    assert c.overlay.states[-1][0] == "ready"
    assert json.loads(c.status_path.read_text())["state"] == "ready"
    assert c.listener is listener


def test_signal_changes_preserve_active_requests_and_results(coordinator):
    c = coordinator
    c.submit("help")
    result = c.overlay.states[-1]
    c.listener_event({"event": "signal_lost"})
    assert c.overlay.states[-1] == result
    c.clear_result()
    assert c.overlay.states[-1][1] == "No microphone signal"
    c.listener_event({"event": "wake"})
    c.listener_event({"event": "signal_restored"})
    assert c.overlay.states[-1][0] == "listening"
    c.submit("open calculator")
    action = c.action
    working = c.overlay.states[-1]
    c.listener_event({"event": "signal_lost"})
    assert c.action is action
    assert c.overlay.states[-1] == working


def test_signal_warning_resets_on_pause_and_reconnect(coordinator, tmp_path):
    c = coordinator
    c.status_path = tmp_path / "freefall-voice-state.json"
    c.listener_event({"event": "signal_lost"})
    c.pause()
    assert not c.signal_lost
    assert json.loads(c.status_path.read_text())["state"] == "paused"
    c.resume()
    c.listener_event({"event": "ready"})
    assert c.overlay.states[-1][0] == "ready"
    c.apply_device(("mic-a", False, True))
    c.listener_event({"event": "signal_lost"})
    c.apply_device(("mic-b", False, True))
    assert not c.signal_lost
    assert json.loads(c.status_path.read_text())["state"] == "reconnecting"
