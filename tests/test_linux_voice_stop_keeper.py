"""Stop helper lifecycle tests without portal, GTK or desktop access."""

import io
import re
import subprocess
from types import SimpleNamespace

from test_voice_coordinator import Glib, Overlay, voice


class Child:
    def __init__(self):
        self.exit_code = None
        self.stdin = io.StringIO()

    def poll(self):
        return self.exit_code


def setup_coordinator(tmp_path, monkeypatch):
    calls = []
    terminated = []
    now = [100.0]

    def popen(argv, **kwargs):
        child = Child()
        calls.append((argv, kwargs, child))
        return child

    def terminate(child, **kwargs):
        if child is not None:
            child.exit_code = 0
            terminated.append(child)

    monkeypatch.setattr(voice, "terminate", terminate)
    monkeypatch.setattr(voice.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(voice.threading, "Thread", lambda **kwargs: SimpleNamespace(start=lambda: None))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-test")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "hypr-test")
    monkeypatch.delenv("FREEFALL_NO_RESTORE_TOKEN", raising=False)
    marker = tmp_path / "freefall" / "voice-screen-enabled"
    marker.parent.mkdir()
    c = voice.Coordinator(Glib(), Overlay, tmp_path, lock_check=lambda: False, popen=popen)
    return c, calls, terminated, now, marker


def test_only_action_and_monitor_share_service_id(tmp_path, monkeypatch):
    c, calls, _, _, marker = setup_coordinator(tmp_path, monkeypatch)
    monkeypatch.setenv(voice.STOP_ID_ENV, "inherited-invalid")
    c.refresh_stop_monitor()
    assert not calls
    marker.write_text("1\n")
    c.refresh_stop_monitor()
    argv, kwargs, monitor = calls[0]
    assert argv == [str(tmp_path / "bin/freefall-linux"), "--voice-stop-monitor"]
    stop_id = kwargs["env"][voice.STOP_ID_ENV]
    assert re.fullmatch(r"[0-9a-f]{32}", stop_id)
    assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
    c.start_listener()
    assert voice.STOP_ID_ENV not in calls[1][1]["env"]
    c.handle_command("Open Calculator")
    assert calls[2][1]["env"][voice.STOP_ID_ENV] == stop_id
    assert c.stop_monitor is monitor


def test_pause_keeps_monitor_until_action_exit(tmp_path, monkeypatch):
    c, calls, terminated, _, marker = setup_coordinator(tmp_path, monkeypatch)
    marker.write_text("1\n")
    c.handle_command("Open Firefox")
    monitor = calls[0][2]
    prior_id = c.stop_monitor_id
    c.pause()
    assert monitor not in terminated
    c.action_event({"event": "exit"})
    assert monitor in terminated
    assert c.stop_monitor_id is None
    c.submit("Open Calculator")
    assert c.paused and c.listener is None
    assert c.stop_monitor is not monitor
    assert re.fullmatch(r"[0-9a-f]{32}", c.stop_monitor_id)
    assert calls[-1][1]["env"][voice.STOP_ID_ENV] == c.stop_monitor_id != prior_id


def test_death_backoff_and_new_id(tmp_path, monkeypatch):
    c, calls, _, now, marker = setup_coordinator(tmp_path, monkeypatch)
    marker.write_text("1\n")
    c.refresh_stop_monitor()
    original_id = c.stop_monitor_id
    c.stop_monitor.exit_code = 1
    c.refresh_stop_monitor()
    assert c.stop_monitor_id is None
    now[0] += voice.STOP_MONITOR_RETRY_SECONDS - 1
    c.refresh_stop_monitor()
    assert len(calls) == 1
    now[0] += 1
    c.refresh_stop_monitor()
    assert c.stop_monitor_id != original_id
    assert len(calls) == 2


def test_lock_cancels_action_before_monitor_and_unlock_restarts(tmp_path, monkeypatch):
    c, calls, terminated, _, marker = setup_coordinator(tmp_path, monkeypatch)
    marker.write_text("1\n")
    c.handle_command("Open Firefox")
    monitor, action = calls[0][2], calls[1][2]
    c.apply_lock(True)
    assert terminated == [action, monitor]
    assert c.stop_monitor_id is None
    c.apply_lock(False)
    assert c.stop_monitor is not None
    c.close()
    assert c.stop_monitor is None


def test_settings_closes_monitor_before_launching_manual_gui(tmp_path, monkeypatch):
    c, calls, terminated, _, marker = setup_coordinator(tmp_path, monkeypatch)
    marker.write_text("1\n")
    c.refresh_stop_monitor()
    monitor = c.stop_monitor
    c.settings()
    assert monitor in terminated
    assert c.paused
    assert calls[-1][0][0] == "/usr/bin/systemd-run"
    c.refresh_stop_monitor()
    assert len(calls) == 2
