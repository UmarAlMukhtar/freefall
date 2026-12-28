"""A pointing result may authorize review of the same visible target only."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
spec = importlib.util.spec_from_file_location("voice_grounded_test", VOICE / "grounded.py")
grounded = importlib.util.module_from_spec(spec)
spec.loader.exec_module(grounded)


@pytest.mark.parametrize(
    "text",
    [
        "Click it.",
        "Click that",
        "Tap it",
        "Could you click on it, please?",
        "Tap that one?",
        "Now click it.",
        "Okay, now please click that.",
        "Click the one you just highlighted",
        "Tap the button you pointed to",
        "Would you now tap on the one you just pointed to, please?",
    ],
)
def test_single_pronoun_click(text):
    assert grounded.matches(text)


@pytest.mark.parametrize(
    "text",
    [
        "Don't click it",
        "Click it then press Enter",
        "Type Click it.",
        "‘Click it.’",
        "Click the other one",
        "What happens when I click it?",
        "Click a hidden label",
        "Okay, now do not click that.",
        "Type Okay, now click it.",
        "Click the one you highlighted and press Enter.",
        "Click the thing over there.",
        "Turn it on.",
        "Toggle the button you pointed to.",
    ],
)
def test_other_requests_do_not_reuse_anchor(text):
    assert not grounded.matches(text)


@pytest.fixture
def scene(monkeypatch):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(grounded.time, "monotonic", lambda: clock.now)
    foreground = {
        "pid": 42,
        "class": "test-browser",
        "address": "0xabc",
        "title": "Private window title",
        "workspace": {"id": 2},
        "at": [100, 200],
        "size": [800, 600],
        "monitor": 1,
        "mapped": True,
    }
    target = grounded.Target(
        42,
        "0xabc",
        "test-browser",
        "Private window title",
        2,
        (100, 200, 800, 600),
        1,
        "Display",
        (0, 0, 1920, 1200),
        1.0,
        0,
        (0, 0),
        100.0,
        "test-session",
    )
    anchor = {
        "pid": 42,
        "window": "0xabc",
        "rect": [400, 500, 80, 30],
        "outer": [100, 200, 800, 600],
        "monitor": 1,
        "workspace": 2,
        "observed_at": 99.0,
        **grounded.point.anchor_view(foreground),
    }
    api = SimpleNamespace()
    accessibility_window = object()
    ax = SimpleNamespace(
        name="Filters",
        get_process_id=lambda: 42,
        queryAction=lambda: SimpleNamespace(nActions=1, getName=lambda _: "press"),
    )
    state = SimpleNamespace(rect=(400, 500, 80, 30), enabled=True, private=False, match=(accessibility_window, ax, 42))
    monkeypatch.setitem(sys.modules, "pyatspi", api)
    monkeypatch.setattr(grounded.point, "active_compositor_window", lambda **_: foreground)
    monkeypatch.setattr(grounded.point, "secure_attributes", lambda node: state.private and node is ax)
    monkeypatch.setattr(
        grounded.point, "has_states", lambda node, api, flags: state.enabled and "STATE_ENABLED" in flags
    )
    monkeypatch.setattr(grounded.point, "target_rect", lambda *_, **__: state.rect)

    def find_control(_api, labels, *, missing):
        assert missing == []
        return state.match if "filters" in labels else None

    monkeypatch.setattr(grounded.point, "find_control", find_control)
    return SimpleNamespace(anchor=anchor, foreground=foreground, target=target, state=state, clock=clock, ax=ax)


def test_grounding_preserves_only_label_and_fingerprint_and_resolves_live_rect(scene):
    ref = grounded.remember("Point to the Filters button.", {"op": "outline", "anchor": scene.anchor})
    assert set(ref) == {"label", "fingerprint", "observed_at"}
    assert ref["label"] == "the filters button"
    assert grounded.valid(ref)
    assert grounded.resolve(ref, scene.target) == (440, 515)
    assert str(scene.target.pid) not in str(ref["label"])
    assert "Private window title" not in str(ref)


@pytest.mark.parametrize(
    ("text", "op"),
    [
        ("Point to Delete", "outline"),
        ("Point to the Pay button", "outline"),
        ("Point to password", "outline"),
        ("Point to Filters and type private words", "outline"),
        ("Type Point to Filters", "outline"),
        ("Point to Filters", "callout"),
    ],
)
def test_only_nonprivate_outline_requests_are_retained(scene, text, op):
    assert grounded.remember(text, {"op": op, "anchor": scene.anchor}) is None


@pytest.mark.parametrize(
    "fact", ["rect", "pid", "window", "outer", "workspace", "monitor", "title_hash", "observed_at"]
)
def test_incomplete_anchor_is_rejected(scene, fact):
    scene.anchor.pop(fact)
    assert grounded.remember("Point to Filters", {"op": "outline", "anchor": scene.anchor}) is None


@pytest.mark.parametrize(
    "change", ["expired", "new-window", "tab", "moved", "ambiguous", "disabled", "private", "no-action"]
)
def test_revalidation_fails_without_returning_coordinates(scene, change):
    ref = grounded.remember("Point to Filters", {"op": "outline", "anchor": scene.anchor})
    if change == "expired":
        scene.clock.now += grounded.MAX_AGE
    elif change == "new-window":
        scene.foreground["address"] = "0xdef"
    elif change == "tab":
        scene.foreground["title"] = "Another tab"
    elif change == "moved":
        scene.state.rect = (401, 500, 80, 30)
    elif change == "ambiguous":
        scene.state.match = None
    elif change == "disabled":
        scene.state.enabled = False
    elif change == "no-action":
        scene.ax.queryAction = lambda: SimpleNamespace(nActions=0)
    else:
        scene.state.private = True
    with pytest.raises(ValueError, match="Point to it again"):
        grounded.resolve(ref, scene.target)


def test_malformed_reference_is_rejected():
    for ref in (None, [], {}, {"label": "x", "fingerprint": "x", "observed_at": float("nan")}):
        assert not grounded.valid(ref)
