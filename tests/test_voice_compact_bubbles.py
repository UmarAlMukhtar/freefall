"""Verify compact overlay layout contracts without opening a desktop."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def methods():
    voice = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    tree = ast.parse((voice / "overlay.py").read_text(encoding="utf-8"))
    overlay = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Overlay")
    selected = {"_arrange_surfaces", "_update_body", "_update_input_region"}
    methods = ast.Module(
        body=[node for node in overlay.body if isinstance(node, ast.FunctionDef) and node.name in selected],
        type_ignores=[],
    )
    align = SimpleNamespace(START="left", END="right", CENTER="center")
    namespace = {
        "Gtk": SimpleNamespace(Align=align),
        "cairo": SimpleNamespace(Region=list),
    }
    exec(compile(methods, "overlay_layout", "exec"), namespace)
    return namespace


class Widget:
    def __init__(self, content="", *, mapped=False, coordinate=(0, 0)):
        self.text = content
        self.mapped = mapped
        self.coordinate = coordinate
        self.visible = False
        self.alignment = None
        self.offset_start = self.offset_end = 0
        self.children = {}

    def get_text(self):
        return self.text

    def set_visible(self, visible):
        self.visible = visible

    def get_visible(self):
        return self.visible

    def get_mapped(self):
        return self.mapped

    def translate_coordinates(self, *_):
        return self.coordinate

    def get_allocated_width(self):
        return 36

    def get_allocated_height(self):
        return 20

    def set_halign(self, value):
        self.alignment = value

    def reorder_child(self, widget, index):
        self.children[index] = widget

    def set_margin_start(self, value):
        self.offset_start = value

    def set_margin_end(self, value):
        self.offset_end = value

    def queue_draw(self):
        pass


@pytest.mark.parametrize(
    ("state", "text", "preview", "typing", "visible"),
    [
        ("listening", "", "", False, False),
        ("listening", "", "What's on screen?", False, True),
        ("thinking", "", "", False, True),
        ("working", "Checking Brave", "", False, True),
        ("done", "Found the matching chat.", "", False, True),
        ("error", "Select a window", "", False, True),
        ("done", "Found the matching chat.", "", True, False),
    ],
)
def test_feedback_uses_detached_bubble(methods, state, text, preview, typing, visible):
    overlay = SimpleNamespace(
        state=state,
        _idle_compact=False,
        _typing=typing,
        _mic_paused=False,
        body=Widget(),
        message=Widget(text),
        detail=Widget(),
        status=Widget(),
        transcript=Widget(preview),
        scroll=Widget(),
    )
    methods["_update_body"](overlay)
    assert overlay.body.get_visible() is visible
    assert overlay.transcript.get_visible() is bool(preview)


@pytest.mark.parametrize("placement", ["center", "bottom", "left", "right"])
def test_bubble_tail_faces_control_bar(methods, placement):
    names = ("strip", "pill", "body", "tools", "input_row", "activity")
    overlay = SimpleNamespace(_snap=placement, stack=Widget(), tail=Widget(), **{name: Widget() for name in names})
    methods["_arrange_surfaces"](overlay)
    order = tuple(overlay.stack.children[index] for index in range(len(names)))
    expected = tuple(getattr(overlay, name) for name in names)
    assert order == (expected[::-1] if placement == "bottom" else expected)
    assert overlay.body.children[int(placement == "bottom")] is overlay.tail
    expected_alignment = placement if placement in {"left", "right"} else "center"
    assert overlay.pill.alignment == overlay.tail.alignment == expected_alignment


def test_input_region_excludes_transparent_tail_and_gaps(methods):
    captured = []
    surface = SimpleNamespace(input_shape_combine_region=lambda region, *_: captured.extend(region))
    overlay = SimpleNamespace(
        window=SimpleNamespace(get_window=lambda: surface),
        pill=Widget(mapped=True, coordinate=(140, 0)),
        bubble=Widget(mapped=True, coordinate=(0, 48)),
        tail=Widget(mapped=True, coordinate=(160, 41)),
        strip=Widget(),
        tools=Widget(),
        input_row=Widget(),
        activity=Widget(),
        _add_rounded_region=lambda region, *position: region.append(position),
    )
    methods["_update_input_region"](overlay)
    assert captured == [(140, 0, 36, 20, 21), (0, 48, 36, 20, 15)]
