"""A new draft uses one guarded commit and verifies the exact resulting text."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
SPEC = importlib.util.spec_from_file_location("draft_dictation", VOICE / "dictation.py")
assert SPEC is not None and SPEC.loader is not None
dictation = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dictation)


class Cancelled(OSError):
    pass


@pytest.fixture
def draft(monkeypatch):
    text = SimpleNamespace(
        characterCount=0,
        caretOffset=0,
        getNSelections=lambda: 0,
        getText=lambda *_: pytest.fail("Unexpected read of existing text."),
    )
    field = SimpleNamespace(queryText=lambda: text)
    window = ((27, "0xa1", "notes", "Draft", 1, (0, 0, 800, 400), 0), 430, ("DP-1",))
    state = SimpleNamespace(
        window=window,
        target=(object(), field, 27),
        text=text,
        covered=False,
        consent=True,
        committed=[],
        before=lambda: None,
        after=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "preferences", SimpleNamespace(load=lambda: {"reviewed_gestures": True}))
    monkeypatch.setitem(
        sys.modules,
        "freefall_voice",
        SimpleNamespace(SessionLockCheck=lambda: object(), voice_screen_requested=lambda: True),
    )
    monkeypatch.setitem(sys.modules, "pyatspi", object())
    monkeypatch.setattr(dictation, "_window", lambda pid, lock: state.window)
    monkeypatch.setattr(dictation, "active_target", lambda *args, **kwargs: state.target)
    monkeypatch.setattr(dictation, "_draft_extent", lambda *args: (1, 1, 100, 100))
    monkeypatch.setattr(dictation, "_field_uncovered", lambda *args: not state.covered)
    monkeypatch.setattr(dictation, "_field_length_error", lambda *args: None)
    monkeypatch.setattr(dictation, "NATIVE_VERIFY_SECONDS", 0.035)

    def send(literal, ready):
        state.before()
        if not ready():
            return False
        state.committed.append(literal)
        text.characterCount = text.caretOffset = len(literal)
        text.getText = lambda start, end: literal[start:end]
        state.after()
        return True

    def check():
        if not state.consent:
            raise Cancelled()

    monkeypatch.setitem(sys.modules, "text_input", SimpleNamespace(MAX_TEXT=512, send=send))
    return state, check


def test_draft_writes_exact_unicode_once(draft):
    state, check = draft
    assert dictation.insert_draft("Café, 世界!", ("0xa1", 27, 430), check)
    assert state.committed == ["Café, 世界!"]


@pytest.mark.parametrize("change", ["filled", "selection", "coverage", "identity", "focus"])
def test_draft_refuses_changes_before_commit(draft, change):
    state, check = draft

    def changed():
        if change == "filled":
            state.text.characterCount = 1
        elif change == "selection":
            state.text.getNSelections = lambda: 1
        elif change == "coverage":
            state.covered = True
        elif change == "identity":
            state.window = state.window[0], 431, state.window[2]
        else:
            state.target = None

    state.before = changed
    assert not dictation.insert_draft("Draft", ("0xa1", 27, 430), check)
    assert state.committed == []


def test_draft_propagates_withdrawn_consent_to_caller(draft):
    state, check = draft
    state.before = lambda: setattr(state, "consent", False)
    with pytest.raises(Cancelled):
        dictation.insert_draft("Draft", ("0xa1", 27, 430), check)
    assert state.committed == []


def test_draft_does_not_retry_an_unverified_edit(draft):
    state, check = draft
    state.after = lambda: setattr(state.text, "getText", lambda *_: "Wrong")
    assert not dictation.insert_draft("Draft", ("0xa1", 27, 430), check)
    assert state.committed == ["Draft"]


@pytest.mark.parametrize("intercepted", [False, True])
def test_draft_visibility_walks_gtk_direct_hit_children(monkeypatch, intercepted):
    monkeypatch.syspath_prepend(str(VOICE))
    api = SimpleNamespace(WINDOW_COORDS=1, ROLE_DIALOG=5)
    root = SimpleNamespace(getRole=lambda: 0)
    box = SimpleNamespace(parent=root, getRole=lambda: 1)
    field = SimpleNamespace(parent=box, getRole=lambda: 2)
    sibling = SimpleNamespace(parent=box, getRole=lambda: 3)

    def component(node, rect, hit=None):
        geometry = SimpleNamespace(**dict(zip(("x", "y", "width", "height"), rect)))
        node.queryComponent = lambda: SimpleNamespace(
            getExtents=lambda coord: geometry,
            getAccessibleAtPoint=lambda *_: hit,
        )

    component(root, (0, 0, 800, 400), box)
    component(box, (0, 0, 800, 400), sibling if intercepted else field)
    component(field, (20, 30, 200, 40))
    window = ((27, "0xa1", "notes", "Draft", 1, (100, 100, 800, 400), 0), 430, ("DP-1", (0, 0, 1600, 900)))
    assert dictation._draft_extent(api, (root, field, 27), window) == (None if intercepted else (20, 30, 200, 40))
