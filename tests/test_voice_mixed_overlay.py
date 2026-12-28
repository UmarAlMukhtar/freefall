"""Verify the composer handoff without opening a graphical session."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def composer():
    source = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/overlay.py"
    overlay_tree = ast.parse(source.read_text(encoding="utf-8"))
    overlay_class = next(
        node for node in overlay_tree.body if isinstance(node, ast.ClassDef) and node.name == "Overlay"
    )
    selected = {"_close_input", "_composer_focus_lost", "_key_pressed", "_submit_typed", "_toggle_typing"}
    methods = ast.Module(
        body=[node for node in overlay_class.body if isinstance(node, ast.FunctionDef) and node.name in selected],
        type_ignores=[],
    )
    namespace = {"Gdk": SimpleNamespace(KEY_Escape=27)}
    exec(compile(methods, str(source), "exec"), namespace)
    events = []
    entry = SimpleNamespace(get_text=lambda: "  read this page  ", set_text=lambda text: events.append(("entry", text)))
    overlay = SimpleNamespace(
        _typing=True,
        _controls_open=True,
        entry=entry,
        input_row=SimpleNamespace(hide=lambda: events.append(("input_hidden",))),
        on_typing_cancel=lambda: events.append(("canceled",)),
        _on_submit=lambda text: events.append(("submitted", text)),
        _set_keyboard=lambda active: events.append(("keyboard", active)),
        _set_ready_compact=lambda _: None,
        _schedule_idle_collapse=lambda: None,
    )
    for method in selected:
        setattr(overlay, method, namespace[method].__get__(overlay))
    return overlay, events


def test_submitting_closes_composer_before_the_handoff(composer):
    overlay, events = composer
    overlay._submit_typed()
    assert not overlay._typing
    assert events == [("entry", ""), ("keyboard", False), ("input_hidden",), ("submitted", "read this page")]


@pytest.mark.parametrize("dismissal", ["escape", "blur", "close", "toggle"])
def test_abandoning_a_composer_cancels_once_after_releasing_focus(composer, dismissal):
    overlay, events = composer
    if dismissal == "escape":
        assert overlay._key_pressed(None, SimpleNamespace(keyval=27))
    elif dismissal == "blur":
        assert overlay._composer_focus_lost(None, None) is False
    elif dismissal == "close":
        overlay._close_input()
    else:
        overlay._toggle_typing()
    assert not overlay._typing
    assert events == [("entry", ""), ("keyboard", False), ("input_hidden",), ("canceled",)]
    overlay._composer_focus_lost(None, None)
    assert events.count(("canceled",)) == 1


def test_cancellation_callback_is_optional(composer):
    overlay, events = composer
    overlay.on_typing_cancel = None
    overlay._close_input()
    assert events == [("entry", ""), ("keyboard", False), ("input_hidden",)]


def test_empty_submission_keeps_composer_open(composer):
    overlay, events = composer
    overlay.entry.get_text = lambda: "   "
    overlay._submit_typed()
    assert overlay._typing
    assert not events
