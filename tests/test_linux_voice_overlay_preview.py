"""Verify the GTK overlay preview contract without a desktop session."""

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def preview():
    source = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/overlay.py"
    tree = ast.parse(source.read_text())
    overlay = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "Overlay")
    method = next(node for node in overlay.body if isinstance(node, ast.FunctionDef) and node.name == "preview")
    namespace = {"STATES": {"listening": ("Listening", None)}}
    exec(compile(ast.Module(body=[method], type_ignores=[]), str(source), "exec"), namespace)
    return namespace["preview"]


class Label:
    def __init__(self):
        self.text = ""
        self.writes = []

    def get_text(self):
        return self.text

    def set_text(self, text):
        self.text = text
        self.writes.append(text)


@pytest.fixture
def overlay():
    return SimpleNamespace(
        _closed=False,
        _typing=False,
        _minimized=False,
        _mic_paused=False,
        state="listening",
        transcript=Label(),
        status=Label(),
    )


def test_plain_text_updates_once_and_preserves_state(preview, overlay):
    preview(overlay, "Hello\n <b>there</b>")
    preview(overlay, "Hello <b>there</b>")
    assert overlay.transcript.writes == ["Hello <b>there</b>"]
    assert overlay.state == "listening"
    assert overlay.status.text == "Listening"


def test_preview_keeps_latest_words_and_clears(preview, overlay):
    preview(overlay, "word " * 500 + "final")
    assert 100 < len(overlay.transcript.text) <= 140
    assert overlay.transcript.text.startswith("word ")
    assert overlay.transcript.text.endswith("final")
    preview(overlay, "")
    assert overlay.transcript.text == ""


def test_preview_bounds_unbroken_word(preview, overlay):
    preview(overlay, "x" * 900)
    assert len(overlay.transcript.text) == 140
    assert overlay.transcript.text.endswith("…")
    assert overlay.transcript.text.startswith("x")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "thinking"),
        ("state", "working"),
        ("state", "done"),
        ("state", "ready"),
        ("state", "paused"),
        ("state", "error"),
        ("_closed", True),
        ("_typing", True),
        ("_minimized", True),
        ("_mic_paused", True),
    ],
)
def test_preview_ignored_outside_available_listening(preview, overlay, field, value):
    setattr(overlay, field, value)
    preview(overlay, "stale partial")
    assert not overlay.transcript.writes
