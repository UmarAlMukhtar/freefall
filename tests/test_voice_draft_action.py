"""Do not open, disclose or insert an unverified private draft."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def action_module(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setenv("FREEFALL_GLYPH_SHELL", "fixture")
    import action

    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Draft reached the planner"))
    return action


@pytest.mark.parametrize(
    ("command", "launches"),
    [
        ("Open Editor and type Hello, world!", True),
        ("Open Editor then dictate Hello, world!", True),
        ("Open Editor and type Hello, world! Then click Send.", False),
        ("Open YouTube and type Hello, world!", False),
    ],
)
def test_action_dispatches_only_complete_draft(action_module, monkeypatch, command, launches):
    action = action_module
    events = []

    class Gate(action.InputGate):
        def __call__(self, event, _text):
            events.append(event)

    def capture_launch(name, report, *, draft):
        assert name == "editor"
        assert draft == "Hello, world!"
        report("done", "Opened Editor and typed the draft.")

    monkeypatch.setattr(action, "_visible_app_launch", capture_launch)
    action.dispatch(command, lambda event, *_: events.append(event), voice=True, control=Gate(None, None, enabled=True))
    assert events == (["input_begin", "input_end", "done"] if launches else ["error"])


def test_draft_cannot_focus_an_existing_app(action_module, monkeypatch):
    import sys

    from_glyph = SimpleNamespace(launch=lambda *_args, **_kwargs: pytest.fail("Unexpected app launch"))
    monkeypatch.setitem(sys.modules, "glyph_launcher", from_glyph)
    local = action_module.local_actions
    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(
        local,
        "_hypr_windows",
        lambda _: [{"class": "Fixture", "initialClass": "Fixture", "pid": 500, "address": "0x123"}],
    )
    monkeypatch.setattr(local, "_existing_window", lambda *_args, **_kwargs: pytest.fail("Unexpected app focus"))
    result = local.launch_glyph_entry(
        ("fixture.desktop", "Fixture", object()),
        check=lambda: None,
        progress=lambda _: None,
        remember_window=lambda _: pytest.fail("Unexpected identity binding"),
    )
    assert "already has a window open" in result


@pytest.mark.parametrize("inventory", [{}, [None], [{"class": "Other"}]])
def test_draft_denies_unverified_inventory(action_module, monkeypatch, inventory):
    import sys

    local = action_module.local_actions
    monkeypatch.setitem(sys.modules, "glyph_launcher", SimpleNamespace(launch=lambda *_, **kw: pytest.fail("Launch")))
    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(local, "_hypr_windows", lambda _: inventory)
    with pytest.raises(ValueError, match="window inventory"):
        local.launch_glyph_entry(
            ("fixture.desktop", "Fixture", object()),
            check=lambda: None,
            progress=lambda _: None,
            remember_window=lambda _: pytest.fail("Unexpected identity binding"),
        )


def test_draft_aborts_when_matching_window_arrives_during_review(action_module, monkeypatch):
    import sys

    local = action_module.local_actions
    windows = []
    mutations = []

    def launch(*_, before_activate, remember_window, **_kwargs):
        windows.append({"class": "Fixture", "initialClass": "Fixture", "pid": 500, "address": "0x123"})
        before_activate()
        mutations.append("activation")
        return True

    monkeypatch.setitem(sys.modules, "glyph_launcher", SimpleNamespace(launch=launch))
    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(local, "_hypr_windows", lambda _: list(windows))
    with pytest.raises(ValueError, match="appeared before activation"):
        local.launch_glyph_entry(
            ("fixture.desktop", "Fixture", object()),
            check=lambda: None,
            progress=lambda _: None,
            remember_window=lambda _: pytest.fail("Unexpected identity binding"),
        )
    assert not mutations


@pytest.mark.parametrize("condition", ["unique", "duplicate", "foreground_changed"])
def test_draft_foreground_requires_unique_inventory(action_module, monkeypatch, condition):
    local = action_module.local_actions
    target = {"class": "Fixture", "initialClass": "Fixture", "pid": 500, "address": "0x123"}
    other = target | {"address": "0x456", "pid": 501}
    windows = [target, other] if condition == "duplicate" else [target]
    active = other if condition == "foreground_changed" else target

    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(local, "_hypr_windows", lambda command: windows if command == "clients" else active)
    monkeypatch.setattr(local, "_window_identity", lambda value, _keys: (value["address"], value["pid"], 321))
    identity = local.glyph_foreground_identity(("fixture.desktop", "Fixture", object()))
    assert identity == (("0x123", 500, 321) if condition == "unique" else None)


@pytest.mark.parametrize("state", ["ready", "no_binding", "changed_window", "approval_expired", "no_caret"])
def test_draft_uses_only_bound_new_window_and_original_review(action_module, monkeypatch, state):
    import freefall_voice
    import gesture_review
    import gestures
    import native_view

    action = action_module
    local = action.local_actions
    target = SimpleNamespace(same_view=lambda other: other is target)
    expected = ("0x100", 501, 321)
    clock = [100.0, 1000.0]
    calls = []
    reports = []
    monkeypatch.setenv("FREEFALL_VOICE_STOP_ID", "fixture")
    monkeypatch.setattr(action.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(action.time, "clock_gettime", lambda _: clock[1])
    monkeypatch.setattr(freefall_voice, "SessionLockCheck", lambda: lambda **_: False)
    monkeypatch.setattr(freefall_voice, "voice_screen_requested", lambda: True)
    monkeypatch.setattr(gestures.preferences, "load", lambda: {"reviewed_gestures": True})
    monkeypatch.setattr(gestures, "capture_target", lambda **_: target)
    monkeypatch.setattr(native_view, "View", lambda *_: nullcontext(SimpleNamespace(cancelled=lambda: False)))
    monkeypatch.setattr(local, "glyph_entry", lambda _: ("fixture.desktop", "Fixture", object()))
    monkeypatch.setattr(local, "eligible_glyph_draft_entry", lambda _: True)
    monkeypatch.setattr(
        local,
        "glyph_foreground_identity",
        lambda _: ("0x101", expected[1], expected[2]) if state == "changed_window" else expected,
    )

    def review(_target, display_name, *, cancelled, countdown_allowed, draft):
        assert display_name == "Fixture"
        assert draft is True
        assert not cancelled()
        return True

    def launch(_entry, *, check, observe, progress, remember_window):
        check()
        if state == "approval_expired":
            clock[0] += 3.1
            clock[1] += 3.1
        if state != "no_binding":
            remember_window(expected)
        return "Opened Fixture."

    def insert(literal, identity, check):
        check()
        calls.append((literal, identity))
        return state != "no_caret"

    monkeypatch.setattr(gesture_review, "review_launch", review)
    monkeypatch.setattr(local, "launch_glyph_entry", launch)
    monkeypatch.setattr(action.dictation, "insert_draft", insert)
    literal = "Exactly This, please!"
    if state in {"ready", "no_caret"}:
        action._visible_app_launch("fixture", lambda *event: reports.append(event), draft=literal)
        assert calls == [(literal, expected)]
        assert reports[-1][0] == ("done" if state == "ready" else "error")
    else:
        with pytest.raises(action.InputInterrupted, match="draft was stopped or unverified"):
            action._visible_app_launch("fixture", lambda *event: reports.append(event), draft=literal)
        assert not calls
    assert all(literal not in str(event) for event in reports)


@pytest.mark.parametrize("condition", ["unique", "duplicate_at_receipt", "different_receipt"])
def test_draft_binds_only_the_unique_initial_glyph_receipt(action_module, monkeypatch, condition):
    import sys

    local = action_module.local_actions
    target = {"class": "Fixture", "initialClass": "Fixture", "pid": 500, "address": "0x123"}
    other = target | {"address": "0x456", "pid": 501}
    activated = []
    receipt_reads = []
    bound = []
    identity = ("0x123", 500, 321)

    def launch(*_, before_activate, remember_window, **_kwargs):
        before_activate()
        activated.append(True)
        remember_window(identity)
        return True

    def compositor(command):
        if command == "activewindow":
            return other if condition == "different_receipt" else target
        if not activated:
            return []
        receipt_reads.append(command)
        if condition == "duplicate_at_receipt" and len(receipt_reads) == 1:
            return [target, other]
        return [target]

    monkeypatch.setitem(sys.modules, "glyph_launcher", SimpleNamespace(launch=launch))
    monkeypatch.setattr(local, "_app_window_keys", lambda *_: {"fixture"})
    monkeypatch.setattr(local, "_hypr_windows", compositor)
    monkeypatch.setattr(local, "_window_identity", lambda value, _keys: (value["address"], value["pid"], 321))
    entry = ("fixture.desktop", "Fixture", object())
    callbacks = {"check": lambda: None, "progress": lambda _: None, "remember_window": bound.append}
    if condition == "unique":
        assert local.launch_glyph_entry(entry, **callbacks) == "Opened Fixture."
        assert bound == [identity]
    else:
        with pytest.raises(ValueError, match="unique new app window at activation"):
            local.launch_glyph_entry(entry, **callbacks)
        assert bound == []
    assert receipt_reads == ["clients"]
