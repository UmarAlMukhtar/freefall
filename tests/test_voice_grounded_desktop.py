"""Test the reviewed pointer path used for a previous outline."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


@pytest.fixture
def desktop(monkeypatch):
    voice = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    monkeypatch.syspath_prepend(str(voice))
    spec = importlib.util.spec_from_file_location("grounded_desktop_under_test", voice / "desktop_turn.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def reviewed_turn(desktop, monkeypatch):
    events = []
    point = [(200, 330), (200, 330)]
    target = SimpleNamespace(rect=(100, 100, 400, 400))
    frames = iter((b"before", b"after", b"result"))
    override = SimpleNamespace(approve=True, grant=True, patch=True, now=100.0, expiry=101.0, expire_at=None)

    def resolve(_reference, active):
        assert active is target
        events.append("resolve")
        return point.pop(0)

    class View:
        def __init__(self, active, _report):
            assert active is target

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def cancelled(self):
            return False

        def frame(self):
            return next(frames)

    def review(active, gesture, **options):
        assert active is target and gesture.kind == "click"
        assert "countdown_allowed" not in options
        events.append("review")
        if override.expire_at == "review":
            override.now = override.expiry
        return override.approve and not options["cancelled"]()

    def execute(active, gesture, *, authorized, cancelled, locked, verify):
        assert active is target and gesture.at == (200, 330)
        assert authorized() and not cancelled() and not locked()
        if override.expire_at == "after_motion":
            events.append("motion")
            override.now = override.expiry
            if not authorized():
                raise desktop.gestures.GestureInterrupted("Pointer control was stopped.")
        events.append("click")
        return SimpleNamespace(dispatched=True, verified=True, evidence=verify())

    monkeypatch.setitem(
        sys.modules,
        "grounded",
        SimpleNamespace(
            matches=lambda text: text == "click that",
            valid=lambda reference: bool(reference) and override.now < override.expiry,
            resolve=resolve,
        ),
    )
    monkeypatch.setitem(sys.modules, "gesture_review", SimpleNamespace(review=review))
    monkeypatch.setitem(sys.modules, "native_view", SimpleNamespace(View=View))
    monkeypatch.setitem(
        sys.modules,
        "freefall_voice",
        SimpleNamespace(
            SessionLockCheck=lambda: lambda **_: False,
            voice_screen_requested=lambda: override.grant,
        ),
    )
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setenv("FREEFALL_VOICE_STOP_ID", "stop-id")
    monkeypatch.setattr(desktop.time, "monotonic", lambda: override.now)
    monkeypatch.setattr(desktop.preferences, "load", lambda: {"reviewed_gestures": True, "action_countdown": True})
    monkeypatch.setattr(desktop.gestures, "available", lambda: True)
    monkeypatch.setattr(desktop.gestures, "capture_target", lambda **_: target)
    monkeypatch.setattr(desktop.gestures, "_check_shape", lambda *_: None)
    monkeypatch.setattr(desktop.gestures, "execute", execute)
    monkeypatch.setattr(desktop, "_same_target", lambda *_args, **_options: target)
    monkeypatch.setattr(desktop, "_unobstructed_frame", lambda view, *_args, **_opts: view.frame())
    monkeypatch.setattr(desktop, "_observation", lambda *_: "The visible area changed.")
    monkeypatch.setattr(desktop, "_locate", lambda *_: pytest.fail("The named OCR route must not run."))
    monkeypatch.setattr(desktop.visual_target, "same_patch", lambda *_: override.patch)
    return override, point, events


def test_deictic_click_rechecks_prior_outline_and_sends_once(desktop, reviewed_turn):
    _, _, events = reviewed_turn
    reported = []
    assert desktop.try_grounded("click that", {"reference": True}, lambda *args, **_: reported.append(args))
    assert events == ["resolve", "review", "resolve", "click"]
    assert reported[-1] == ("done", "Clicked once. The visible area changed.")


@pytest.mark.parametrize("failure", ["no_outline", "no_grant", "declined", "changed_frame", "moved_control"])
def test_deictic_click_refuses_without_falling_back(desktop, reviewed_turn, failure):
    options, point, events = reviewed_turn
    point_ref = None if failure == "no_outline" else {"reference": True}
    options.grant = failure != "no_grant"
    options.approve = failure != "declined"
    options.patch = failure != "changed_frame"
    if failure == "moved_control":
        point[1] = (201, 330)
    reported = []
    assert desktop.try_grounded("click that", point_ref, lambda *args, **_: reported.append(args))
    assert "click" not in events
    assert reported[-1][0] == "error"


def test_named_click_remains_available_to_the_normal_router(desktop, reviewed_turn):
    _, _, events = reviewed_turn
    assert not desktop.try_grounded("click Filters", None, lambda *_: pytest.fail("Unexpected report"))
    assert events == []


@pytest.mark.parametrize(
    ("expiry", "sequence"),
    [
        ("review", ["resolve", "review"]),
        ("after_motion", ["resolve", "review", "resolve", "motion"]),
    ],
)
def test_outline_expiring_after_initial_resolve_prevents_click(desktop, reviewed_turn, expiry, sequence):
    options, _, events = reviewed_turn
    options.expire_at = expiry
    reported = []
    assert desktop.try_grounded("click that", {"reference": True}, lambda *args, **_: reported.append(args))
    assert events == sequence
    assert reported[-1][0] == "error"
