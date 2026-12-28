"""Action IPC admits grounded references only for the exact local click."""

import io
import json
from pathlib import Path
import sys

import pytest


@pytest.fixture
def modules(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    import action
    import desktop_turn
    import grounded

    reference = {"label": "fixture control", "fingerprint": "a" * 64, "observed_at": 10}
    monkeypatch.setattr(grounded, "valid", lambda value: value == reference)
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected planner fallthrough"))
    return action, desktop_turn, grounded, reference


@pytest.mark.parametrize("typed", [True, False])
def test_reference_routes_to_one_supervised_local_gesture(modules, monkeypatch, typed):
    action, desktop_turn, _, ref = modules
    events = []

    class Gate(action.InputGate):
        def __call__(self, event, _text):
            events.append(event)

    def try_grounded(text, ref, report):
        events.append((text, ref))
        report("input_begin", "")
        report("input_end", "")
        report("done", "Clicked once.")
        return True

    monkeypatch.setattr(desktop_turn, "try_grounded", try_grounded)
    action.dispatch(
        "Click it",
        lambda *event: events.append(event),
        point_ref=ref,
        voice=not typed,
        typed_continuation=typed,
        control=Gate(None, None, enabled=True),
    )
    assert events == [
        ("Click it", ref),
        "input_begin",
        "input_end",
        ("done", "Clicked once.", ""),
    ]


@pytest.mark.parametrize(
    "extras",
    [
        {"point_ref": None},
        {"point_ref": {"bad": "shape"}},
        {"control": None},
        {"voice": False},
        {"voice": True, "typed_continuation": True},
        {"personal": True},
        {"screen_context": True},
        {"preferred": "spotify"},
        {"conversation": {}},
        {"previous_command": "open brave"},
        {"correction_key": "brave"},
    ],
)
def test_missing_or_mixed_reference_cannot_send_input(modules, monkeypatch, extras):
    action, desktop_turn, grounded, ref = modules
    events = []
    monkeypatch.setattr(desktop_turn, "try_grounded", lambda *_: pytest.fail("Unexpected click"))
    context = {"point_ref": ref, "voice": True, "control": action.InputGate(None, None, enabled=True)}
    action.dispatch("Tap that one", lambda *event: events.append(event), **(context | extras))
    assert events == [("error", grounded.FAILURE)]


def test_no_reference_on_other_intent(modules):
    action, _, grounded, ref = modules
    events = []
    action.dispatch("Open Brave", lambda *event: events.append(event), point_ref=ref, voice=True)
    assert events == [("error", grounded.FAILURE)]


@pytest.mark.parametrize("authorized", [True, False])
def test_ipc_requires_input_gate_and_local_scope(modules, monkeypatch, authorized):
    action, _, grounded, ref = modules
    events = []
    request = {
        "text": "Click it",
        "point_ref": ref,
        "typed_continuation": True,
        "input_gate": authorized,
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(action, "dispatch", lambda *args, **kwargs: events.append((args, kwargs)))
    monkeypatch.setattr(action, "emit", lambda *event: events.append(event))
    action.main()
    if authorized:
        assert events == [
            (("Click it",), {"point_ref": ref, "typed_continuation": True, "preferred": "", "screen_context": False}),
        ]
    else:
        assert events == [("error", grounded.FAILURE)]
