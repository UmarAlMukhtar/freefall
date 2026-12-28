"""The Glyph guard must bind foreground state and send at most one click."""

from contextlib import contextmanager
import importlib
import json
from pathlib import Path
import sys

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"


@pytest.fixture
def pointer_guard(monkeypatch):
    monkeypatch.syspath_prepend(str(VOICE))
    monkeypatch.delitem(sys.modules, "glyph_pointer", raising=False)
    module = importlib.import_module("glyph_pointer")
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture")
    monkeypatch.setenv("WAYLAND_DISPLAY", "fixture")
    state = {"cursor": (1000, 100), "entries": [], "workspace": 2, "sent": [], "cancelled": False}
    state.update(batch_count=0, single_reads=[], foreground={})

    def snapshot(command):
        if command == "monitors":
            return [
                {
                    "id": 1,
                    "name": "DP-1",
                    "focused": True,
                    "activeWorkspace": {"id": state["workspace"]},
                    "specialWorkspace": {"id": 0},
                    "scale": 1.25,
                    "transform": 0,
                    "x": 800,
                    "y": 0,
                    "width": 1600,
                    "height": 1000,
                }
            ]
        if command == "layers":
            return {"DP-1": {"levels": {"0": [], "1": [], "2": [], "3": state["entries"]}}}
        if command == "cursorpos":
            return dict(zip(("x", "y"), state["cursor"]))
        assert command == "activewindow"
        return state["foreground"]

    def read(command):
        state["single_reads"].append(command)
        return snapshot(command)

    def read_hyprctl(*args):
        assert args == ("--batch", "j/monitors ; j/activewindow ; j/layers ; j/cursorpos")
        state["batch_count"] += 1
        if "batch_override" in state:
            return state["batch_override"]
        names = ("monitors", "activewindow", "layers", "cursorpos")
        return "\n\n".join(json.dumps(snapshot(name), indent=2) for name in names).encode()

    def check():
        if state["cancelled"]:
            raise module.GestureInterrupted("Stop requested.")

    class Pointer:
        def send(self, message):
            check()
            state["sent"].append(message)
            if message.startswith("move "):
                _, x, y = message.split()
                state["cursor"] = 800 + int(x), int(y)
            else:
                assert message == "click"
                state["entries"].clear()

    @contextmanager
    def transport(target, check):
        check()
        assert target.monitor == "DP-1"
        assert target.monitor_rect == (800, 0, 1280, 800)
        yield Pointer()

    def show():
        state["entries"].append(
            {"namespace": "glyph-launcher", "address": "0xcafe", "pid": 42, "x": 0, "y": 0, "w": 1280, "h": 800}
        )

    monkeypatch.setattr(module, "_read", read)
    monkeypatch.setattr(module, "_read_hyprctl", read_hyprctl)
    monkeypatch.setattr(module, "_cursor", lambda: state["cursor"])
    monkeypatch.setattr(module, "_transport", transport)
    monkeypatch.setattr(module.time, "sleep", lambda _seconds: None)
    return module, module.Guard(check), state, show


def test_glyph_guard_moves_real_pointer_then_clicks_once(pointer_guard):
    module, guard, state, show = pointer_guard
    marks = []
    guard.before_open()
    show()
    guard.bind(1280, 800)

    def confirm():
        assert state["cursor"] == (1400, 400)
        assert marks[-1] == (600, 400)
        assert "click" not in state["sent"]

    guard.activate((600, 400), lambda x, y: marks.append((x, y)), confirm)
    assert state["sent"] == ["move 300 175", "move 400 250", "move 500 325", "move 600 400", "click"]
    assert guard.closed()
    with pytest.raises(module.GestureInterrupted):
        guard.activate((600, 400), lambda *_: None, confirm)
    assert state["sent"].count("click") == 1


def test_glyph_guard_observes_after_the_mutation_guard_expires(pointer_guard):
    module, guard, state, show = pointer_guard
    guard.before_open()
    show()
    guard.bind(1280, 800)
    guard.activate((600, 400), lambda *_: None, lambda: True)
    state["cancelled"] = True
    observations = []
    assert guard.closed(observe=lambda: observations.append("permission checked"))
    assert observations == ["permission checked"]

    def deny():
        raise module.GestureInterrupted("Observation cancelled.")

    with pytest.raises(module.GestureInterrupted, match="Observation cancelled"):
        guard.closed(observe=deny)


def test_glyph_guard_detects_pointer_takeover_between_steps(pointer_guard):
    module, guard, state, show = pointer_guard
    guard.before_open()
    show()
    guard.bind(1280, 800)

    def take_over(*_):
        state["cursor"] = (1200, 460)

    with pytest.raises(module.GestureInterrupted):
        guard.activate((600, 400), take_over, lambda: True)
    assert state["sent"] == ["move 300 175"]


def test_glyph_guard_refuses_already_open_launcher(pointer_guard):
    module, guard, state, show = pointer_guard
    show()
    with pytest.raises(module.GestureInterrupted, match="already open"):
        guard.before_open()
    assert not state["sent"]


@pytest.mark.parametrize("change", ("geometry", "cursor", "workspace", "foreground", "replaced", "overlay", "cancel"))
def test_glyph_guard_rechecks_after_target_validation(pointer_guard, change):
    module, guard, state, show = pointer_guard
    guard.before_open()
    show()
    guard.bind(1280, 800)

    def changed():
        if change == "geometry":
            state["entries"][0]["w"] -= 1
        elif change == "cursor":
            state["cursor"] = 1405, 400
        elif change == "workspace":
            state["workspace"] = 3
        elif change == "foreground":
            state["foreground"] = {
                "pid": 321,
                "address": "0xabcd",
                "class": "OtherApp",
                "mapped": True,
                "workspace": {"id": 2},
                "at": [810, 10],
                "size": [800, 500],
                "monitor": 1,
            }
        elif change == "replaced":
            state["entries"][0]["address"] = "0xbeef"
        elif change == "overlay":
            state["entries"].append({**state["entries"][0], "namespace": "other", "address": "0xbeef"})
        else:
            state["cancelled"] = True

    with pytest.raises(module.GestureInterrupted):
        guard.activate((600, 400), lambda *_: None, changed)
    assert "click" not in state["sent"]


def test_glyph_guard_reads_one_fresh_batch_for_each_verification(pointer_guard):
    module, guard, state, show = pointer_guard
    guard.before_open()
    show()
    guard.bind(1280, 800)
    assert state["batch_count"] == 1
    single_reads = state["single_reads"].copy()
    guard.verify()
    state["cursor"] = (1050, 100)
    with pytest.raises(module.GestureInterrupted):
        guard.verify()
    assert state["batch_count"] == 3
    assert state["single_reads"] == single_reads


@pytest.mark.parametrize(
    "payload",
    [
        b"[] {} {}",
        b"[] {} {} {",
        b"[] {} {} {} {}",
        b"[] {} {} {} ok",
        b"[]{} {} {}",
        b"[] {} {} {}x",
        b"{} [] {} {}",
        b"[] {} [] {}",
        b'[] {} {} {"x": 1, "x": 2, "y": 3}',
        b'[] {} {} {"x": NaN, "y": 3}',
        b'[] {} {} {"x": 1, "y": 3}\xff',
    ],
)
def test_glyph_guard_rejects_malformed_batch_without_single_read_fallback(pointer_guard, payload):
    module, guard, state, show = pointer_guard
    guard.before_open()
    show()
    guard.bind(1280, 800)
    single_reads = state["single_reads"].copy()
    state["batch_override"] = payload
    with pytest.raises(module.GestureInterrupted, match="launcher, desktop or cursor changed"):
        guard.activate((600, 400), lambda *_: None, lambda: True)
    assert state["batch_count"] == 2
    assert state["single_reads"] == single_reads
    assert state["sent"] == []
