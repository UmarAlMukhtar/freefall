"""The typed reply handoff retains only local, validated context."""

import io
import json
from pathlib import Path
import sys

import pytest


@pytest.fixture
def action_module(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    import action

    return action


@pytest.mark.parametrize(
    "extras",
    [
        {"voice": True},
        {"personal": True},
        {"correction_key": "brave"},
        {"previous_command": "open brave"},
        {"screen_context": "true"},
        {"preferred": ["brave", "0x100"]},
        {"typed_continuation": "true"},
        {"_local_only": True},
    ],
)
def test_typed_continuation_rejects_voice_or_invalid_scope(action_module, monkeypatch, extras):
    events = []
    monkeypatch.setattr(action_module, "hosted", lambda *_: pytest.fail("Unexpected planner request"))
    action_module.dispatch(
        "Could you elaborate?",
        report=lambda *event: events.append(event),
        **({"typed_continuation": True} | extras),
    )
    assert events == [("error", "Freefall received an invalid keyboard follow-up.")]


def test_typed_followup_never_routes_to_remote_backend(action_module, monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "openai")
    monkeypatch.setattr(action_module, "hosted", lambda *_: pytest.fail("Unexpected external planner request"))
    events = []
    action_module.dispatch(
        "Could you elaborate?",
        report=lambda *event: events.append(event),
        typed_continuation=True,
    )
    assert events == [("error", "Freefall received an invalid keyboard follow-up.")]


@pytest.mark.parametrize("typed_continuation,screen_context", [(True, False), (True, True), (False, False)])
def test_typed_followup_context_in_dispatch(action_module, monkeypatch, typed_continuation, screen_context):
    history = {"question": "What is granulation?", "answer": "It is a textured surface."}
    calls = []

    def planner(text, _report, **context):
        calls.append((text, context))

    monkeypatch.setattr(action_module, "clean_conversation", lambda value: history if value == history else None)
    monkeypatch.setattr(action_module, "hosted", planner)
    action_module.dispatch(
        "Could you elaborate?",
        typed_continuation=typed_continuation,
        screen_context=screen_context,
        conversation=history,
    )
    assert calls == [
        (
            "elaborate?",
            {"screen_context": True} if screen_context else ({"conversation": history} if typed_continuation else {}),
        )
    ]


def test_stdin_filters_context_and_preserves_player(action_module, monkeypatch):
    accepted = []
    context = {
        "text": "Could you elaborate?",
        "typed_continuation": True,
        "preferred": "spotify",
        "screen_context": True,
        "conversation": {"secret": "must not be forwarded"},
        "youtube_target": [123, "0x100"],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(context) + "\n"))
    monkeypatch.setattr(action_module, "dispatch", lambda text, **kwargs: accepted.append((text, kwargs)))
    action_module.main()
    assert accepted == [
        (
            context["text"],
            {"typed_continuation": True, "preferred": "spotify", "screen_context": True},
        )
    ]
