"""Verify the visible Glyph transaction with a synthetic IPC peer."""

import importlib
from pathlib import Path
import sys

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
try:
    launcher = importlib.import_module("glyph_launcher")
finally:
    sys.path.pop(0)


@pytest.fixture
def peer(monkeypatch, tmp_path):
    shell = tmp_path / "shell.qml"
    shell.touch()
    monkeypatch.setenv("FREEFALL_GLYPH_SHELL", str(shell))
    calls = []
    settings = {"visible": False, "engaged": False, "query": "", "clicked": False, "fault": None}
    results = [{"id": "org.example.Editor", "name": "Editor", "rect": [300.25, 200.25, 32, 32]}]

    def call(path, method, *args):
        assert path == shell
        calls.append((method, *args))
        if method == "begin":
            settings.update(visible=True, engaged=True)
        elif method == "append":
            prefix, chunk = args
            assert prefix == settings["query"] and 1 <= len(chunk) <= 4
            settings["query"] += "x" if settings["fault"] == "readback" else chunk
        elif method == "mark":
            return {"ok": True}
        elif method == "release":
            settings.update(visible=False, engaged=False)
        if not settings["engaged"]:
            return {"shown": settings["visible"], "engaged": False}
        field_y = 90
        if settings["query"]:
            if settings["fault"] == "tiny_field_drift":
                field_y += 0.0000001097
            elif settings["fault"] == "moved_field":
                field_y += 1
        return {
            "shown": settings["visible"],
            "engaged": True,
            "ready": settings["visible"],
            "query": settings["query"],
            "caret": len(settings["query"]),
            "field": [64, field_y, 350, 36],
            "width": 1024,
            "height": 768,
            "results": results,
            "interrupted": settings["clicked"],
        }

    class Guard:
        def __init__(self, check):
            self.check = check

        def before_open(self):
            self.check()

        def bind(self, width, height):
            assert (width, height) == (1024, 768)

        def verify(self):
            self.check()
            assert settings["visible"]

        def activate(self, point, *, mark, revalidate):
            assert point == (316, 216)
            mark(*point)
            if settings["fault"] == "moved":
                results[0] = {**results[0], "rect": [700, 200, 32, 32]}
            elif settings["fault"] == "covered_after_mark":
                results[1] = {**results[1], "rect": [317, 208, 20, 20]}
            revalidate()
            settings.update(visible=False, clicked=True)
            calls.append(("click", point))

        def closed(self, *, observe):
            observe()
            return not settings["visible"]

    def identity(window, keys):
        assert window == "activewindow" and keys == {"editor"}
        return (1, 2, 3) if settings["clicked"] and settings["fault"] != "focus" else None

    monkeypatch.setattr(launcher, "_call", call)
    monkeypatch.setattr(launcher.glyph_pointer, "Guard", Guard)
    monkeypatch.setattr(launcher.local_actions, "_hypr_windows", lambda requested: requested)
    monkeypatch.setattr(launcher.local_actions, "_window_identity", identity)
    return calls, results, settings


def run(check=lambda: None, observe=None):
    return launcher.launch(
        "org.example.Editor.desktop",
        "Editor",
        {"editor"},
        check=check,
        progress=lambda text: None,
        observe=observe,
    )


def test_click_follows_exact_search_and_foreground_verification(peer):
    calls, _, _ = peer
    assert run() is True
    assert [call for call in calls if call[0] == "append"] == [
        ("append", "", "Ed"),
        ("append", "Ed", "it"),
        ("append", "Edit", "or"),
    ]
    assert [call for call in calls if call[0] == "click"] == [("click", (316, 216))]
    assert calls[-1] == ("release",)


@pytest.mark.parametrize("fault", ["tiny_field_drift", "moved_field"])
def test_field_settling_tolerates_subpixel_drift_without_accepting_movement(peer, fault):
    calls, _, settings = peer
    settings["fault"] = fault
    if fault == "tiny_field_drift":
        assert run() is True
        assert [call for call in calls if call[0] == "click"] == [("click", (316, 216))]
    else:
        with pytest.raises(ValueError):
            run()
        assert all(call[0] != "click" for call in calls)
    assert calls[-1] == ("release",)


@pytest.mark.parametrize("fault", ["moved", "readback", "duplicate", "already_open"])
def test_unverified_target_receives_no_click(peer, fault):
    calls, results, settings = peer
    settings["fault"] = fault
    if fault == "duplicate":
        results.append({**results[0], "id": "other.desktop"})
    elif fault == "already_open":
        settings["visible"] = True
    with pytest.raises(ValueError):
        run()
    assert all(call[0] != "click" for call in calls)
    assert calls == [("inspect",)] if fault == "already_open" else calls[-1] == ("release",)


def test_revoke_during_typing_releases_session(peer):
    calls, _, _ = peer

    def check():
        if ("append", "", "Ed") in calls:
            raise launcher.glyph_pointer.GestureInterrupted("Interrupted.")

    with pytest.raises(launcher.glyph_pointer.GestureInterrupted):
        run(check)
    assert [call for call in calls if call[0] in {"append", "mark", "click", "release"}] == [
        ("append", "", "Ed"),
        ("release",),
    ]


@pytest.mark.parametrize(
    "other_bounds",
    [
        [302, 200, 32, 32],
        [314.8, 210, 2, 20],
        [-1, 200, 32, 32],
        [350, 200, float("nan"), 32],
    ],
)
def test_other_result_cannot_cover_the_rounded_destination_or_hide_bad_bounds(peer, other_bounds):
    calls, results, _ = peer
    results.append({"id": "other.desktop", "name": "Viewer", "rect": other_bounds})
    with pytest.raises(ValueError):
        run()
    assert not any(call[0] in {"mark", "click"} for call in calls)


def test_another_result_cannot_move_within_cursor_tolerance_before_click(peer):
    calls, results, settings = peer
    settings["fault"] = "covered_after_mark"
    results.append({"id": "other.desktop", "name": "Viewer", "rect": [332.25, 200.25, 32, 32]})
    with pytest.raises(ValueError):
        run()
    assert any(call[0] == "mark" for call in calls)
    assert not any(call[0] == "click" for call in calls)


def test_adjacent_visible_result_does_not_block_the_click(peer):
    calls, results, _ = peer
    results.append({"id": "other.desktop", "name": "Viewer", "rect": [332.25, 200.25, 32, 32]})
    assert run() is True
    assert [call for call in calls if call[0] == "click"] == [("click", (316, 216))]


def test_failed_focus_verification_does_not_click_again(peer, monkeypatch):
    calls, _, settings = peer
    settings["fault"] = "focus"
    ticks = iter(range(100))
    monkeypatch.setattr(launcher.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    with pytest.raises(ValueError):
        run()
    assert [call for call in calls if call[0] == "click"] == [("click", (316, 216))]
    assert calls[-1] == ("release",)


def test_slow_foreground_verification_uses_observe_only_after_click(peer, monkeypatch):
    calls, _, settings = peer
    observations = []
    foreground_reads = []

    def check():
        if settings["clicked"]:
            raise launcher.glyph_pointer.GestureInterrupted("Approval expired.")

    def observe():
        assert settings["clicked"]
        observations.append("observe")

    def slow_identity(window, keys):
        foreground_reads.append(window)
        return (1, 2, 3) if len(foreground_reads) == 3 else None

    monkeypatch.setattr(launcher.local_actions, "_window_identity", slow_identity)
    monkeypatch.setattr(launcher.time, "sleep", lambda _: None)
    assert run(check, observe) is True
    assert len(foreground_reads) == 3
    assert len(observations) >= 4
    assert [call for call in calls if call[0] == "click"] == [("click", (316, 216))]
