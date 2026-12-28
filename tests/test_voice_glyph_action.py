"""Guard the optional visible launcher route against bypass and fallback."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def action_module(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setenv("FREEFALL_GLYPH_SHELL", "fixture")
    import action

    return action


@pytest.mark.parametrize("command,name", [("Open browser", "browser"), ("Please open Brave", "brave")])
def test_glyph_launch_has_one_input_ticket(action_module, monkeypatch, command, name):
    action = action_module
    events = []

    class Gate(action.InputGate):
        def __call__(self, event, _text):
            events.append(event)

    def launch(target, report):
        events.append(target)
        report("error", "Fixture refused")

    monkeypatch.setattr(action, "_visible_app_launch", launch)
    monkeypatch.setattr(action.local_actions, "perform", lambda *_: pytest.fail("Unexpected Gio fallback"))
    action.dispatch(command, lambda event, *_: events.append(event), control=Gate(None, None, enabled=True))
    assert events == ["input_begin", name, "input_end", "error"]


def test_no_input_gate_means_no_launch(action_module, monkeypatch):
    action = action_module
    errors = []
    monkeypatch.setattr(action, "_visible_app_launch", lambda *_: pytest.fail("Unexpected Glyph launch"))
    monkeypatch.setattr(action.local_actions, "perform", lambda *_: pytest.fail("Unexpected Gio fallback"))
    action.dispatch("Open browser", lambda event, *_: errors.append(event))
    assert errors == ["error"]


def test_preexisting_route_when_disabled(action_module, monkeypatch):
    action = action_module
    monkeypatch.delenv("FREEFALL_GLYPH_SHELL")
    monkeypatch.setattr(action, "_visible_app_launch", lambda *_: pytest.fail("Unexpected Glyph launch"))
    monkeypatch.setattr(action.local_actions, "perform", lambda _: "Opened Brave.")
    events = []
    action.dispatch("Open Brave", lambda *event: events.append(event))
    assert events == [("done", "Opened Brave.")]


@pytest.mark.parametrize("existing,verified", [(False, False), (False, True), (True, True)])
def test_glyph_launch_prefers_verified_window(action_module, monkeypatch, existing, verified):
    local = action_module.local_actions
    calls = []

    def launch(desktop_id, name, keys, *, check, progress):
        check()
        calls.append((desktop_id, name, keys))
        return verified

    monkeypatch.setitem(sys.modules, "glyph_launcher", SimpleNamespace(launch=launch))
    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(local, "_existing_window", lambda _keys, **_: ("0x101", 123, 1) if existing else None)
    result = local.launch_glyph_entry(("fixture.desktop", "Fixture", None), check=lambda: None, progress=lambda _: None)
    if existing:
        assert result == "Focused Fixture."
        assert calls == []
    else:
        assert result.startswith("Opened " if verified else "Could not confirm ")
        assert calls == [("fixture.desktop", "Fixture", {"fixture"})]


@pytest.mark.parametrize(
    ("elapsed", "boot_elapsed", "observation", "revoked"),
    [(3.0, 3.0, False, False), (0.05, 0.6, False, False), (3.2, 3.2, True, False), (3.2, 3.2, True, True)],
)
def test_launch_checks_mutation_and_observation_separately(
    action_module, monkeypatch, elapsed, boot_elapsed, observation, revoked
):
    from contextlib import nullcontext

    import freefall_voice
    import gesture_review
    import gestures
    import native_view

    action = action_module
    clock = [100.0, 1000.0]
    mutations = []
    calls = []
    approval_live = [True]
    reports = []
    target = SimpleNamespace(same_view=lambda other: other is target)

    monkeypatch.setenv("FREEFALL_VOICE_STOP_ID", "fixture")
    monkeypatch.setattr(action.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(action.time, "clock_gettime", lambda _: clock[1])
    monkeypatch.setattr(freefall_voice, "SessionLockCheck", lambda: lambda **_: False)
    monkeypatch.setattr(freefall_voice, "voice_screen_requested", lambda: approval_live[0])
    monkeypatch.setattr(gestures.preferences, "load", lambda: {"reviewed_gestures": True, "action_countdown": True})
    monkeypatch.setattr(gestures, "capture_target", lambda **_: target)
    monkeypatch.setattr(gesture_review, "review_launch", lambda *_, **kw: kw["countdown_allowed"]())
    monkeypatch.setattr(native_view, "View", lambda *_: nullcontext(SimpleNamespace(cancelled=lambda: False)))
    monkeypatch.setattr(action.local_actions, "glyph_entry", lambda _: ("brave.desktop", "Brave", object()))

    def delayed_dispatch(_entry, *, check, observe, progress):
        check()
        calls.append("started")
        clock[0] += elapsed
        clock[1] += boot_elapsed
        approval_live[0] = not revoked
        if observation:
            observe()
            return "Opened Brave."
        check()
        mutations.append("late click")

    monkeypatch.setattr(action.local_actions, "launch_glyph_entry", delayed_dispatch)
    if observation and not revoked:
        action._visible_app_launch("brave", lambda *event, **_: reports.append(event))
        assert reports[-1] == ("done", "Opened Brave.")
    else:
        expected = "Application launch stopped" if revoked else "approval expired.*Check the desktop"
        with pytest.raises(action.InputInterrupted, match=expected):
            action._visible_app_launch("brave", lambda *_: None)
    assert calls == ["started"]
    assert mutations == []


def test_app_name_cannot_be_truncated_for_review(action_module, monkeypatch):
    import freefall_voice
    import gestures

    action = action_module
    errors = []
    monkeypatch.setenv("FREEFALL_VOICE_STOP_ID", "fixture")
    monkeypatch.setattr(freefall_voice, "SessionLockCheck", lambda: lambda **_: False)
    monkeypatch.setattr(freefall_voice, "voice_screen_requested", lambda: True)
    monkeypatch.setattr(gestures.preferences, "load", lambda: {"reviewed_gestures": True})
    monkeypatch.setattr(gestures, "capture_target", lambda **_: pytest.fail("Opened ambiguous review"))
    monkeypatch.setattr(action.local_actions, "glyph_entry", lambda _: ("fixture.desktop", "a" * 65, object()))
    action._visible_app_launch("fixture", lambda *event: errors.append(event))
    assert errors == [("error", "Could not display the full app name for a safe launch review.")]


@pytest.mark.parametrize("change", ["expired", "different_window", "duplicate_window"])
def test_focus_revalidates_after_compositor_version_lookup(action_module, monkeypatch, change):
    local = action_module.local_actions
    after_version = []
    initial = {"class": "Fixture", "address": "0x123", "pid": 500, "started": 100}
    replacement = initial | {"started": 101}
    additional = initial | {"address": "0x124", "pid": 501}

    def read(compositor_command):
        if compositor_command == "version":
            after_version.append(compositor_command)
            return {"version": "0.57.1"}
        if compositor_command == "activewindow":
            return {}
        assert compositor_command == "clients"
        if not after_version:
            return [initial]
        if change == "different_window":
            return [replacement]
        if change == "duplicate_window":
            return [initial, additional]
        return [initial]

    def valid_approval():
        if change == "expired" and after_version:
            raise InterruptedError("Approval expired")

    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture")
    monkeypatch.setattr(local, "_hypr_windows", read)
    monkeypatch.setattr(
        local,
        "_window_identity",
        lambda value, keys: (
            (value["address"], value["pid"], value["started"]) if local._window_matches(value, keys) else None
        ),
    )
    monkeypatch.setattr(local, "run", lambda *_: pytest.fail("Dispatched focus with stale or ambiguous approval"))
    with pytest.raises(InterruptedError if change == "expired" else ValueError):
        local._existing_window({"fixture"}, before_focus=valid_approval)
    assert after_version == ["version"]
