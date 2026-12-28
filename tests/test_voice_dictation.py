"""Hermetic tests of the accessibility-only voice dictation operation."""

import importlib.util
from pathlib import Path
import sys

import pytest


MODULE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/dictation.py"
spec = importlib.util.spec_from_file_location("voice_dictation", MODULE)
dictation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dictation)


class State:
    def __init__(self, values):
        self.values = values

    def contains(self, state):
        return state in self.values


class Node:
    def __init__(self, role, states=(), name="", children=(), attrs=None, pid=123):
        self.role = role
        self.states = set(states)
        self.name = name
        self.children = list(children)
        self.attrs = attrs if attrs is not None else {}
        self.pid = pid
        self.caretOffset = 7
        self.characterCount = 13
        self.reads = []
        self.written = ""
        self.selections = 0
        self.caret_moves = []
        self.accept_move = True
        self.insertions = []
        self.accept = True
        self.transform = lambda text: text

    @property
    def childCount(self):
        return len(self.children)

    def __getitem__(self, idx):
        return self.children[idx]

    def getRole(self):
        return self.role

    def getState(self):
        return State(self.states)

    def get_attributes(self):
        return self.attrs

    def get_process_id(self):
        return self.pid

    def queryEditableText(self):
        return self

    def queryText(self):
        return self

    def insertText(self, caret, content, length):
        self.insertions.append((caret, content, length))
        if self.accept:
            self.written = self.transform(content.encode("utf-8")[:length].decode("utf-8"))
            self.characterCount += len(self.written)
        return self.accept

    def getText(self, start, end):
        self.reads.append((start, end))
        offset = self.insertions[-1][0]
        assert (start, end) == (offset, offset + len(self.written))
        return self.written

    def getNSelections(self):
        return self.selections

    def setCaretOffset(self, offset):
        self.caret_moves.append(offset)
        if self.accept_move:
            self.caretOffset = offset
        return self.accept_move


class API:
    def __init__(self, desktop):
        self.Registry = self
        self.desktop = desktop
        for name in (
            *dictation.FRAME_ROLES,
            *dictation.BLOCKED_ROLES,
            *dictation.EDITABLE_ROLES,
            *dictation.VISIBLE_STATES,
            *dictation.FIELD_STATES,
            "STATE_ACTIVE",
            "STATE_DEFUNCT",
        ):
            setattr(self, name, name)

    def getDesktop(self, _):
        return self.desktop


def scene(monkeypatch, field=None, app_name="Text Editor", ancestor=None):
    visible = dictation.VISIBLE_STATES
    if field is None:
        field = Node("ROLE_ENTRY", (*visible, *dictation.FIELD_STATES))
    body = field
    if ancestor is not None:
        ancestor.children.append(field)
        body = ancestor
    window = Node("ROLE_FRAME", (*visible, "STATE_ACTIVE"), children=[body])
    app = Node("app", name=app_name, children=[window])
    desktop = Node("desktop", children=[app])
    api = API(desktop)
    monkeypatch.setitem(sys.modules, "pyatspi", api)
    return desktop, window, field


@pytest.mark.parametrize(
    "utterance",
    [
        "open calculator",
        "write something",
        "maybe type hello",
        "run echo hello",
        "typewriter test",
    ],
)
def test_unrelated_commands_are_not_handled(utterance):
    assert dictation.insert(utterance) is None


@pytest.mark.parametrize("prefix", ["type ", "TYPE ", "type this ", "dictate ", "insert text "])
def test_explicit_prefixes_insert_literal_suffix(monkeypatch, prefix):
    _, _, field = scene(monkeypatch)
    literal = "Hello, café! नमस्ते 🐈  "
    assert dictation.insert(prefix + literal) == "Text inserted."
    assert field.insertions == [(7, literal, len(literal.encode("utf-8")))]
    assert field.reads == [(7, 7 + len(literal))]


@pytest.mark.parametrize(
    "command",
    [
        "type \nhello",
        "type hello\tworld",
        "type hello\x00world",
        "type hello\u2028world",
    ],
)
def test_never_insert_control_or_submission_characters(monkeypatch, command):
    _, _, field = scene(monkeypatch)
    assert "unsupported" in dictation.insert(command)
    assert not field.insertions


def test_requires_focused_active_window(monkeypatch):
    _, window, field = scene(monkeypatch)
    window.states.remove("STATE_ACTIVE")
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


@pytest.mark.parametrize(
    "state",
    [
        "STATE_FOCUSED",
        "STATE_EDITABLE",
        "STATE_SENSITIVE",
        "STATE_VISIBLE",
        "STATE_SHOWING",
    ],
)
def test_requires_editable_visible_focus(monkeypatch, state):
    _, _, field = scene(monkeypatch)
    field.states.remove(state)
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


def test_accepts_gtk4_focused_field_without_deprecated_enabled_state(monkeypatch):
    field = Node(
        "ROLE_ENTRY",
        (
            "STATE_VISIBLE",
            "STATE_SHOWING",
            "STATE_EDITABLE",
            "STATE_FOCUSED",
            "STATE_SENSITIVE",
        ),
    )
    scene(monkeypatch, field=field)
    assert dictation.insert("type hello") == "Text inserted."
    assert field.insertions == [(7, "hello", 5)]


@pytest.mark.parametrize("role", dictation.BLOCKED_ROLES)
def test_blocks_unsafe_field_roles(monkeypatch, role):
    _, _, field = scene(monkeypatch)
    field.role = role
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


@pytest.mark.parametrize(
    "attrs",
    [
        {"input-purpose": "password"},
        {"autocomplete": "one-time-code"},
        {"input-type": "password"},
        {"protected": "true"},
        {"autocomplete": "api-key"},
    ],
)
def test_blocks_sensitive_metadata(monkeypatch, attrs):
    _, _, field = scene(monkeypatch)
    field.attrs = attrs
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


@pytest.mark.parametrize("name", ["org.gnome.Console", "org.gnome.Terminal", "kitty", "Bitwarden", "hyprlock"])
def test_blocks_unsafe_active_apps(monkeypatch, name):
    _, _, field = scene(monkeypatch, app_name=name)
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


def test_blocks_target_with_terminal_ancestor(monkeypatch):
    ancestor = Node("ROLE_TERMINAL", dictation.VISIBLE_STATES)
    _, _, field = scene(monkeypatch, ancestor=ancestor)
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


def test_rejects_ambiguous_focus(monkeypatch):
    _, window, field = scene(monkeypatch)
    second = Node("ROLE_ENTRY", (*dictation.VISIBLE_STATES, *dictation.FIELD_STATES))
    window.children.append(second)
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions and not second.insertions


def test_rejects_cross_process_target(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.pid += 1
    assert dictation.insert("type hello") == dictation.UNAVAILABLE
    assert not field.insertions


def test_revalidates_stale_focus(monkeypatch):
    _, _, field = scene(monkeypatch)

    def query():
        field.states.remove("STATE_FOCUSED")
        return field

    field.queryText = query
    assert "changed" in dictation.insert("type hello")
    assert not field.insertions


def test_reports_rejected_insertion(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.accept = False
    assert dictation.insert("type hello") == "The field did not accept the dictated text."
    assert not field.reads


def test_unverified_when_widget_truncates_successful_insertion(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.transform = lambda text: text[:4]
    assert dictation.insert("type café!") == dictation.UNVERIFIED
    assert field.written == "café"
    assert len(field.insertions) == 1
    assert not field.reads


def test_unverified_when_widget_changes_inserted_text(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.transform = str.upper
    assert dictation.insert("type café") == dictation.UNVERIFIED
    assert field.written == "CAFÉ"
    assert len(field.insertions) == 1
    assert field.reads == [(7, 11)]


def test_no_readback_when_focus_leaves_after_insert(monkeypatch):
    _, _, field = scene(monkeypatch)

    def move_focus(text):
        field.states.remove("STATE_FOCUSED")
        return text

    field.transform = move_focus
    assert dictation.insert("type café") == dictation.UNVERIFIED
    assert len(field.insertions) == 1
    assert not field.reads


def test_successive_dictation_advances_a_stationary_caret(monkeypatch):
    _, _, field = scene(monkeypatch)
    assert dictation.insert("type café") == "Text inserted."
    assert dictation.insert("type  noir") == "Text inserted."
    assert field.insertions == [(7, "café", 5), (11, " noir", 5)]
    assert field.caret_moves == [11, 16]


def test_existing_selection_prevents_explicit_caret_move(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.selections = 1

    def clear_selection(text):
        field.selections = 0
        return text

    field.transform = clear_selection
    assert dictation.insert("type café") == "Text inserted."
    assert not field.caret_moves


def test_caret_move_by_app_or_user_is_respected(monkeypatch):
    _, _, field = scene(monkeypatch)

    def move_caret(text):
        field.caretOffset = 3
        return text

    field.transform = move_caret
    assert dictation.insert("type café") == "Text inserted."
    assert field.caretOffset == 3
    assert not field.caret_moves


def test_failed_caret_move_warns_without_reinserting(monkeypatch):
    _, _, field = scene(monkeypatch)
    field.accept_move = False
    assert dictation.insert("type café") == dictation.CARET_UNVERIFIED
    assert len(field.insertions) == 1
    assert field.caret_moves == [11]
