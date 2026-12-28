"""Hermetic tests for direct local accessibility clicks."""

import sys

import pytest

from test_voice_point import Node, point, scene


class Action:
    nActions = 1

    def __init__(self, result=True):
        self.calls = []
        self.result = result

    def getName(self, index):
        return "click"

    def doAction(self, index):
        self.calls.append(index)
        return self.result


def setup(monkeypatch, *nodes, app="Spotify"):
    api, frame = scene(*nodes, app_name=app)
    monkeypatch.setitem(sys.modules, "pyatspi", api)
    monkeypatch.setattr(point, "compositor_identity", lambda pid: ((app, app), "0x1"))
    return frame


def button(label="Play", result=True):
    node = Node("ROLE_PUSH_BUTTON", label)
    action = Action(result)
    node.queryAction = lambda: action
    return node, action


@pytest.mark.parametrize("text", ["click on the Play button", "click Play in Spotify"])
def test_direct_click(monkeypatch, text):
    node, action = button()
    setup(monkeypatch, node)
    reports = []
    assert point.click(text, lambda *args: reports.append(args))
    assert action.calls == [0]
    assert reports[0][0] == "done"


def test_named_calculator_key(monkeypatch):
    node, action = button("Two")
    setup(monkeypatch, node, app="org.gnome.Calculator")
    reports = []
    assert point.click("in Calculator click two", lambda *args: reports.append(args))
    assert action.calls == [0]
    assert reports[0][0] == "done"


@pytest.mark.parametrize("text", ["click Play in Calculator", "click Play", "click Send", "click Password"])
def test_refuses_wrong_scope_ambiguity_and_unsafe(monkeypatch, text):
    node, action = button()
    setup(monkeypatch, node, button()[0])
    reports = []
    assert point.click(text, lambda *args: reports.append(args))
    assert not action.calls
    assert reports[0][0] == "error"


def test_unknown_label_defers(monkeypatch):
    node, action = button("Export")
    setup(monkeypatch, node)
    assert not point.click("click Export", lambda *args: pytest.fail("reported a local result"))
    assert not action.calls


def test_changed_window_refuses(monkeypatch):
    node, action = button()
    setup(monkeypatch, node)
    identities = iter([(("Spotify",), "0x1"), (("Spotify",), "0x2")])
    monkeypatch.setattr(point, "compositor_identity", lambda pid: next(identities))
    reports = []
    assert point.click("click Play", lambda *args: reports.append(args))
    assert not action.calls
    assert reports[0][0] == "error"


def test_action_failure_is_consumed(monkeypatch):
    node, action = button(result=False)
    setup(monkeypatch, node)
    reports = []
    assert point.click("click Play", lambda *args: reports.append(args))
    assert action.calls == [0]
    assert reports[0][0] == "error"


def test_protected_control_refuses(monkeypatch):
    node, action = button()
    node.attrs = {"protected": "true"}
    setup(monkeypatch, node)
    reports = []
    assert point.click("click Play", lambda *args: reports.append(args))
    assert not action.calls
    assert reports[0][0] == "error"


def test_highlight_is_not_a_click(monkeypatch):
    node, action = button()
    setup(monkeypatch, node)
    assert not point.click("highlight Play", lambda *args: pytest.fail("reported a local result"))
    assert not action.calls


@pytest.mark.parametrize(("spoken", "visible"), [("five", "5"), ("5", "Five")])
def test_calculator_digit_aliases(monkeypatch, spoken, visible):
    node, action = button(visible)
    setup(monkeypatch, node, app="org.gnome.Calculator")
    reports = []
    assert point.click(f"in Calculator click {spoken}", lambda *args: reports.append(args))
    assert action.calls == [0]
    assert reports[0][0] == "done"


def test_calculator_alias_preserves_exact_precedence(monkeypatch):
    exact, exact_action = button("Five")
    alias, alias_action = button("5")
    setup(monkeypatch, exact, alias, app="Calculator")
    assert point.click("click five", lambda *args: None)
    assert exact_action.calls == [0]
    assert not alias_action.calls


def test_calculator_duplicate_alias_refused(monkeypatch):
    first, action = button("5")
    second, second_action = button("5")
    setup(monkeypatch, first, second, app="Calculator")
    reports = []
    assert point.click("click five", lambda *args: reports.append(args))
    assert not action.calls and not second_action.calls
    assert reports[0][0] == "error"


def test_spoken_digit_alias_refused_outside_calculator(monkeypatch):
    node, action = button("5")
    setup(monkeypatch, node, app="Spotify")
    reports = []
    assert point.click("click five", lambda *args: reports.append(args))
    assert not action.calls
    assert reports[0][0] == "error"
