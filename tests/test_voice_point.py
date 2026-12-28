"""Hermetic tests for the local annotation resolver."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/point.py"
spec = importlib.util.spec_from_file_location("voice_point", MODULE)
point = importlib.util.module_from_spec(spec)
spec.loader.exec_module(point)


class Node:
    def __init__(self, role, name="", children=(), extra=(), pid=100, attrs=None):
        self.role = role
        self.name = name
        self.children = list(children)
        self.states = {*point.VISIBLE_STATES, "STATE_SENSITIVE", *extra}
        self.pid = pid
        self.attrs = attrs or {}

    @property
    def childCount(self):
        return len(self.children)

    def __getitem__(self, index):
        return self.children[index]

    def getRole(self):
        return self.role

    def getState(self):
        return self.states

    def get_process_id(self):
        return self.pid

    def get_attributes(self):
        return self.attrs


class State(set):
    def contains(self, value):
        return value in self


class Api:
    def __init__(self, desktop):
        self.Registry = self
        self.desktop = desktop

    def getDesktop(self, index):
        return self.desktop

    def __getattr__(self, name):
        if name.startswith(("ROLE_", "STATE_")):
            return name
        raise AttributeError(name)


def scene(*controls, app_name="Editor"):
    frame = Node("ROLE_FRAME", children=controls, extra={"STATE_ACTIVE"})
    app = Node("ROLE_APPLICATION", app_name, [frame])
    desktop = Node("ROLE_DESKTOP_FRAME", children=[app])
    for node in (frame, app, desktop, *controls):
        node.states = State(node.states)
    return Api(desktop), frame


@pytest.mark.parametrize(
    "text",
    [
        "point to Save",
        "highlight Save button",
        "Circle Save",
        "Show me where the Save button is.",
        "Please, where is the Save button?",
    ],
)
def test_match_and_resolve_exact_visible_control(text):
    control = Node("ROLE_PUSH_BUTTON", "Save")
    api, frame = scene(control)
    assert point.matches(text)
    assert point.find_control(api, point.parse(text)) == (frame, control, 100)


def test_full_label_precedence():
    short = Node("ROLE_PUSH_BUTTON", "Save")
    full = Node("ROLE_PUSH_BUTTON", "Save button")
    api, frame = scene(short, full)
    assert point.find_control(api, point.parse("highlight Save button")) == (frame, full, 100)


@pytest.mark.parametrize(
    "role,name,attrs",
    [
        ("ROLE_ENTRY", "Hello", {}),
        ("ROLE_PASSWORD_TEXT", "Hello", {}),
        ("ROLE_PUSH_BUTTON", "Password", {}),
        ("ROLE_PUSH_BUTTON", "Hello", {"protected": "true"}),
    ],
)
def test_protected_and_unsupported_controls_rejected(role, name, attrs):
    node = Node(role, name, attrs=attrs)
    api, _ = scene(node)
    assert point.find_control(api, point.parse("highlight " + name)) is None


def test_ambiguous_hidden_and_secure_app_controls():
    a = Node("ROLE_PUSH_BUTTON", "Save")
    b = Node("ROLE_PUSH_BUTTON", "Save")
    api, _ = scene(a, b)
    assert point.find_control(api, point.parse("highlight Save")) is None
    b.states.remove("STATE_SHOWING")
    assert point.find_control(api, point.parse("highlight Save"))[1] is a
    api, _ = scene(a, app_name="Password Manager")
    assert point.find_control(api, point.parse("highlight Save")) is None


def test_no_partial_label():
    api, _ = scene(Node("ROLE_PUSH_BUTTON", "Save draft"))
    assert point.find_control(api, point.parse("highlight Save")) is None


def test_invalid_and_unrelated():
    assert not point.matches("open calculator")
    assert not point.matches("Where is Paris?")
    assert point.show("Where is Paris?") is None
    assert point.show("open calculator") is None
    assert point.matches("highlight")
    assert point.show("highlight").startswith("Could not highlight")


class RectNode(Node):
    def __init__(self, rect):
        super().__init__("ROLE_PUSH_BUTTON")
        self.rect = SimpleNamespace(x=rect[0], y=rect[1], width=rect[2], height=rect[3])
        self.states = State(self.states)

    def queryComponent(self):
        return self

    def getExtents(self, coordinate):
        return self.rect


def test_target_rectangle_wayland_window_relative(monkeypatch):
    api = SimpleNamespace(
        WINDOW_COORDS=1,
        **{key: key for key in ("STATE_VISIBLE", "STATE_SHOWING", "STATE_SENSITIVE", "STATE_DEFUNCT", "STATE_ACTIVE")},
    )
    frame = RectNode((0, 0, 500, 300))
    frame.states.add("STATE_ACTIVE")
    target = RectNode((150, 50, 70, 30))
    monkeypatch.setattr(point, "hyprland_window", lambda pid: (-500, 100, 500, 300))
    assert point.target_rect(api, (frame, target, 100), True) == (-350, 150, 70, 30)
    target.rect.x = 600
    with pytest.raises(ValueError):
        point.target_rect(api, (frame, target, 100), True)
