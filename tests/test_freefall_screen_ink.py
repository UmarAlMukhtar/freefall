"""Regression fixtures for spoken annotation requests and retained marks."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
SPEC = importlib.util.spec_from_file_location("freefall_spoken_annotations", VOICE / "ink.py")
assert SPEC is not None and SPEC.loader is not None
ink = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ink
SPEC.loader.exec_module(ink)


def test_spoken_bubble_preserves_literal_text():
    assert ink.prepare("Could you put a speech bubble saying Check the totals?") == {
        "op": "callout",
        "text": "Check the totals?",
    }


def test_spoken_label_targets_verified_control(monkeypatch):
    anchor = {"rect": [20, 30, 60, 20]}

    def locate(request):
        assert request == "highlight Filters button"
        return anchor

    monkeypatch.setitem(sys.modules, "point", SimpleNamespace(locate=locate))
    assert ink.prepare("Label the Filters button saying Narrow this list.") == {
        "op": "callout",
        "text": "Narrow this list.",
        "anchor": anchor,
    }


@pytest.mark.parametrize(
    ("utterance", "shape"),
    [
        ("Draw a yellow circle around Filters", "circle"),
        ("Draw a yellow rectangle around Filters", "box"),
        ("Draw a yellow arrow to Filters", "arrow"),
        ("Draw a yellow underline under Filters", "underline"),
    ],
)
def test_spoken_shape_reuses_active_control_guard(monkeypatch, utterance, shape):
    def locate(request):
        assert request == "highlight filters"
        return {"rect": [10, 20, 24, 24]}

    monkeypatch.setitem(sys.modules, "point", SimpleNamespace(locate=locate))
    assert ink.prepare(utterance) == {
        "op": "shape",
        "shape": shape,
        "color": "yellow",
        "anchor": {"rect": [10, 20, 24, 24]},
    }


def test_unknown_control_does_not_become_unanchored_shape(monkeypatch):
    monkeypatch.setitem(sys.modules, "point", SimpleNamespace(locate=lambda _request: None))
    with pytest.raises(ValueError, match="unique visible control"):
        ink.prepare("Draw a circle around the password")


def test_show_me_where_marks_the_verified_control(monkeypatch):
    anchor = {"rect": [12, 30, 44, 19]}

    def locate(request):
        assert request == "highlight filters"
        return anchor

    monkeypatch.setitem(sys.modules, "point", SimpleNamespace(locate=locate))
    assert ink.prepare("Show me where Filters is.") == {"op": "outline", "anchor": anchor}


def test_anchored_bubble_keeps_caption_literal_and_display_with_target(monkeypatch):
    anchor = {"rect": [20, 30, 60, 20]}

    def locate(request):
        assert request == "highlight Filters button"
        return anchor

    monkeypatch.setitem(sys.modules, "point", SimpleNamespace(locate=locate))
    assert ink.prepare("Put a speech bubble by the Filters button on display 2. Saying Choose dates.") == {
        "op": "callout",
        "text": "Choose dates.",
        "anchor": anchor,
        "display": 2,
    }
    assert ink.prepare("Put a speech bubble saying Use window on display 2.") == {
        "op": "callout",
        "text": "Use window on display 2.",
    }


@pytest.mark.parametrize("confirmed_absence,same_window", [(True, True), (True, False), (False, True)])
def test_visual_locator_requires_confirmed_absence_and_original_window(monkeypatch, confirmed_absence, same_window):
    window = {"address": "0xa"}
    anchor = {"window": window["address"] if same_window else "0xb"}
    calls = []

    class NoAccessibleMatch(Exception):
        pass

    def locate(request, *, strict_fallback):
        assert request == "highlight Filters button" and strict_fallback
        if confirmed_absence:
            missing = NoAccessibleMatch()
            missing.window = window
            raise missing
        return None

    point = SimpleNamespace(
        NoAccessibleMatch=NoAccessibleMatch,
        locate=locate,
        safe_labels=lambda _request: ("filters button",),
        anchor_matches=lambda response, original: response["window"] == original["address"],
        anchor_view=lambda _original: {"monitor": 0},
    )
    monkeypatch.setitem(sys.modules, "point", point)

    def visual(subject):
        calls.append(subject)
        return anchor

    command = "Put a speech bubble near the Filters button saying Private caption."
    if confirmed_absence and same_window:
        instruction = ink.prepare(command, locate_visual=visual)
        assert instruction["anchor"] == {**anchor, "monitor": 0}
        assert instruction["text"] == "Private caption."
    else:
        with pytest.raises(ValueError, match="unique visible control"):
            ink.prepare(command, locate_visual=visual)
    assert calls == (["filters button"] if confirmed_absence else [])


def test_arrow_shaft_contributes_to_editor_hit_region():
    surface = object.__new__(ink.Surface)
    surface.width, surface.height = 800, 600
    mark = ink.Mark(1, "arrow", ink.Box(280, 152, 54, 30), "red", 20)
    shaft = surface._pointer_path(mark)
    assert shaft is not None
    assert not mark.box.pad(8).contains(*shaft[0])
    assert all(any(box.contains(*point) for box in surface._mark_hit_boxes(mark)) for point in shaft)


def test_reviewed_click_distinguishes_absence_from_ambiguity(monkeypatch):
    monkeypatch.syspath_prepend(str(VOICE))
    import desktop_turn as turn
    import point

    intent = turn.parse("press the library button")
    window = {"address": "0x120"}

    def genuinely_missing(text, *, strict_fallback):
        assert text == "highlight the library button"
        assert strict_fallback is True
        raise point.NoAccessibleMatch(window)

    for ordinary_result in (None, {"window": "0x120"}):
        monkeypatch.setattr(point, "locate", lambda *args, result=ordinary_result, **kwargs: result)
        assert turn._visual_click_window(intent) is None
    monkeypatch.setattr(point, "locate", genuinely_missing)
    assert turn._visual_click_window(intent) is window
    numeric = turn.parse("press the five button")
    assert turn._visual_click_window(numeric) is None
