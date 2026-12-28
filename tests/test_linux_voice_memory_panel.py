"""Headless tests for the management panel's pure helpers and lifecycle."""

import ast
from pathlib import Path
from types import SimpleNamespace


def extract(*names):
    path = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/memory_panel.py"
    tree = ast.parse(path.read_text())
    methods = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MemoryPanel")
    functions = [
        node for node in [*tree.body, *methods.body] if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    namespace = {}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(path), "exec"), namespace)
    return namespace


def test_search_matches_plain_text_across_fields():
    match = extract("matching_items")["matching_items"]
    rows = [
        {"id": 1, "question": "<b>RIDE</b>", "answer": " Bicycle "},
        {"id": 2, "question": "Book", "answer": "Ride"},
    ]
    assert match(rows, "ride bicycle", ("question", "answer")) == rows[:1]
    assert match(rows, "   ", ("question", "answer")) == rows
    assert match(rows, "<b>ride</b>", ("question", "answer")) == rows[:1]
    assert match(rows, "train", ("question", "answer")) == []


def test_enroll_calls_close_before_callback_and_respects_current_permission():
    functions = extract("_can_enroll", "_enroll")
    calls = []
    allowed = False
    panel = SimpleNamespace(
        closed=False,
        can_enroll=lambda: allowed,
        close=lambda: calls.append("close"),
        on_enroll=lambda: calls.append("enroll"),
    )
    panel._can_enroll = lambda: functions["_can_enroll"](panel)
    functions["_enroll"](panel)
    assert not calls
    allowed = True
    functions["_enroll"](panel)
    assert calls == ["close", "enroll"]
    calls.clear()
    panel.closed = True
    functions["_enroll"](panel)
    assert not calls


def test_destroyed_notifies_exactly_once():
    destroy = extract("_destroyed")["_destroyed"]
    removed = []
    closed = []
    destroy.__globals__["Gtk"] = SimpleNamespace(
        StyleContext=SimpleNamespace(remove_provider_for_screen=lambda *args: removed.append(args))
    )
    panel = SimpleNamespace(closed=False, screen="screen", provider="provider", on_close=lambda: closed.append(True))
    destroy(panel)
    destroy(panel)
    assert panel.closed
    assert closed == [True]
    assert removed == [("screen", "provider")]


def test_voice_access_switch_shows_saved_value_and_reverts_failed_write():
    build = extract("_voice_access_card")["_voice_access_card"]
    switch = SimpleNamespace(
        current=True,
        saved=True,
        accessible_name="",
    )
    switch.get_accessible = lambda: switch
    switch.set_name = lambda name: setattr(switch, "accessible_name", name)
    switch.set_valign = lambda _alignment: None
    switch.set_active = lambda value: setattr(switch, "current", value)
    switch.get_state = lambda: switch.saved
    switch.connect = lambda _signal, callback: setattr(switch, "callback", callback)
    build.__globals__["Gtk"] = SimpleNamespace(
        Box=lambda **_kwargs: box(),
        Switch=lambda: switch,
        Align=SimpleNamespace(CENTER="center"),
    )
    writes = []

    def box():
        return SimpleNamespace(pack_start=lambda *_args: None, pack_end=lambda *_args: None)

    def label(text, *_args):
        return SimpleNamespace(
            set_no_show_all=lambda _value: None,
            hide=lambda: None,
            set_text=lambda message: notices.append(message),
            set_visible=lambda _value: None,
        )

    notices = []
    build.__globals__["column"] = lambda _spacing: box()
    build.__globals__["label"] = label
    panel = SimpleNamespace(
        speaker=SimpleNamespace(
            spoken_memory_enabled=lambda: True,
            set_spoken_memory=lambda value: writes.append(value) or False,
        )
    )
    build(panel, box())
    assert switch.accessible_name == "Voice access to memory"
    assert switch.current is True
    switch.current = False
    assert switch.callback(switch, False)
    assert switch.current is True
    assert writes == [False]
    assert notices[-1] == "Unable to change voice access."
