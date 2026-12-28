"""Compound draft parsing preserves one literal payload and rejects other commands."""

import builtins
import importlib.util
from pathlib import Path
import sys

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
spec = importlib.util.spec_from_file_location("voice_draft_request_test", VOICE / "draft_request.py")
draft_request = importlib.util.module_from_spec(spec)
spec.loader.exec_module(draft_request)


@pytest.mark.parametrize(
    ("text", "app", "literal"),
    [
        ("Open my editor and type Hello, world!", "editor", "Hello, world!"),
        ("Launch VS Code and then dictate Hello … Café.", "vs code", "Hello … Café."),
        ("Could you please open Text Editor then type “Keep the Quotes”.", "text editor", "“Keep the Quotes”."),
        ("Please, open editor and type stop", "editor", "stop"),
        ("Open editor then type  two spaces left of this text  ", "editor", " two spaces left of this text  "),
        ("Open editor and type Cats and dogs.", "editor", "Cats and dogs."),
        ("Open editor and type Don't stop.", "editor", "Don't stop."),
        ("Open Notes, then type Plan a walk.", "notes", "Plan a walk."),
        ("Open Notes, and type Plan a walk.", "notes", "Plan a walk."),
        ("Open Notes and type, Plan a walk.", "notes", "Plan a walk."),
        ("Open Notes and then type: Plan a walk.", "notes", "Plan a walk."),
        ("Open Notes, then dictate:  “Café: Plan a walk.”  ", "notes", " “Café: Plan a walk.”  "),
        ("Open Notes then type : Literal punctuation.", "notes", ": Literal punctuation."),
    ],
)
def test_standalone_launch_and_literal(text, app, literal):
    assert draft_request.parse(text) == (app, literal)


@pytest.mark.parametrize(
    "text",
    [
        None,
        "Open editor",
        "Type open editor and type here",
        "Open editor and type ",
        "Open editor and type \ntext",
        "Open editor and type again\x00",
        "Open editor and type invisible\u202etext",
        "Open editor and type First, then press Enter.",
        "Open editor and type Test and send an email.",
        "Open editor and type Test. Save it.",
        "Open editor and type sudo chmod 777 files",
        "Open terminal and type hi.",
        "Open bash and type hi.",
        "Open password manager and dictate hi.",
        "Open 1Password and dictate hi.",
        "Open https://example.invalid and type hi.",
        "Open www.example.invalid and type hi.",
        "Open example.invalid and type hi.",
        "Open editor then open browser and type hi.",
        "Open editor, type hi.",
        "Open editor,, then type hi.",
        "Open editor then type:hi.",
        "Open editor then type,, hi.",
        "Open editor, then type: hi, then press Enter.",
        "Don't open editor and type hi.",
        "Open editor tomorrow and type hi.",
        "Open the app and type hi.",
        "Open editor and type " + "x" * 513,
    ],
)
def test_requests_outside_draft_route_fall_back_to_normal_guards(text):
    assert draft_request.parse(text) is None


def test_shape_match_needs_no_desktop_modules(monkeypatch):
    regular_import = builtins.__import__

    def no_desktop_imports(name, *args, **kwargs):
        assert name not in {"dictation", "local_actions", "text_input"}
        return regular_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_desktop_imports)
    spec.loader.exec_module(draft_request)
    assert draft_request.matches_shape("Open editor and type Hello!")
    assert draft_request.matches_shape("Open terminal then type Stop!")
    assert not draft_request.matches_shape("Type Stop!")
