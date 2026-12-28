"""Spoken directions should identify a visible item without controlling the app."""

import importlib.util
from pathlib import Path

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
spec = importlib.util.spec_from_file_location("action_point_directions", VOICE / "action.py")
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)

ink = importlib.import_module("ink")
point = action.point


@pytest.mark.parametrize(
    ("text", "labels"),
    [
        (
            "Can you point me towards my Fedora Linux Rising chat?",
            ("my fedora linux rising chat", "fedora linux rising chat", "fedora linux rising"),
        ),
        ("Please point me to the Build status tab.", ("the build status tab", "build status tab", "build status")),
        ("Point out my weekly report", ("my weekly report", "weekly report")),
        ("Show me where the Open menu is.", ("the open menu", "open menu", "open")),
        ("Highlight the Billing conversation.", ("the billing conversation", "billing conversation", "billing")),
    ],
)
def test_visible_label_candidates(text, labels):
    assert point.safe_labels(text) == labels
    assert action.launch_authority(text) == ""


@pytest.mark.parametrize(
    "text",
    [
        "Don't point me towards the chat.",
        "Type point me towards the chat.",
        "What does point me towards mean?",
        "Where is Paris?",
        "Where is the closest bus app?",
    ],
)
def test_non_annotation_requests(text):
    assert not point.matches(text)


def test_new_label_cleanup_does_not_expand_click_aliases():
    assert point.parse("highlight my Play chat", read_only=False) == ("my play chat",)


@pytest.mark.parametrize("found", [True, False])
def test_directions_dispatch_to_annotation_without_input_or_hosted_chat(monkeypatch, found):
    text = "Can you point me towards my Fedora Linux Rising chat?"
    anchor = {"rect": [23, 34, 120, 24], "pid": 42}
    calls = []
    events = []

    def locate(command):
        calls.append(point.safe_labels(command))
        return anchor if found else None

    def forbidden(*_args, **_kwargs):
        pytest.fail("A read-only direction reached input or hosted chat")

    monkeypatch.setattr(point, "locate", locate)
    monkeypatch.setattr(action, "hosted", forbidden)
    monkeypatch.setattr(action, "input_call", forbidden)
    action.dispatch(text, lambda *args, **kwargs: events.append((args, kwargs)), control=object())

    assert calls == [("my fedora linux rising chat", "fedora linux rising chat", "fedora linux rising")]
    if found:
        assert events == [(("ink", ""), {"instruction": {"op": "outline", "anchor": anchor}})]
    else:
        assert events == [(("error", point.FAILURE), {})]


def test_visual_fallback_uses_requested_chat_title_on_verified_foreground(monkeypatch):
    window = {"address": "0xabcd", "pid": 42}
    anchor = {"rect": [23, 34, 120, 24], "pid": 42, "window": window["address"]}
    calls = []

    def missing(_text, *, strict_fallback):
        assert strict_fallback
        raise point.NoAccessibleMatch(window)

    def locate_visual(subject):
        calls.append(subject)
        return anchor

    monkeypatch.setattr(point, "locate", missing)
    monkeypatch.setattr(point, "anchor_matches", lambda target, view: target is anchor and view is window)
    assert ink.prepare_point("Point me towards my test chat", locate_visual=locate_visual) == {
        "op": "outline",
        "anchor": anchor,
    }
    assert calls == ["test"]
    monkeypatch.setattr(point, "anchor_matches", lambda _target, _view: False)
    with pytest.raises(ValueError, match="current screen"):
        ink.prepare_point("Point me towards my test chat", locate_visual=locate_visual)
