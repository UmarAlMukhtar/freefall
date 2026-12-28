"""An explicit app activation can be followed by a novel bounded visual goal."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_app_goal_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)

TARGET = (42, "0xabc")


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Open Files and show me only the oldest items", ("open", "files", "show me only the oldest items")),
        (
            "Please switch to Calculator, then make the digits easier to read",
            ("switch to", "calculator", "make the digits easier to read"),
        ),
        ("Open Firefox and click back", None),
        ("Open Brave and set volume to 10 percent", None),
        ("Open Brave and open Spotify", None),
        ("Show me the oldest items", None),
    ],
)
def test_split_goal(text, expected):
    assert hosted.app_goal.split_goal(text) == expected


def setup_request(monkeypatch, text, *, decision="action", active=False, running=True):
    calls = []
    found = active

    def consent():
        calls.append("consent")

    async def decide(goal, *, screen_context):
        calls.append(("decide", goal, screen_context))
        return decision

    def target(app):
        calls.append(("target", app))
        if not found:
            raise hosted.RequestError("Not focused")
        return TARGET

    def focus(app):
        nonlocal found
        calls.append(("focus", app))
        if running:
            found = True
            return "Focused " + app + "."
        return hosted.local_actions.MissingFocus(app)

    def launch(app):
        nonlocal found
        calls.append(("launch", app))
        found = True
        return "Opened " + app + "."

    def ask(goal, private, *, inferred_target):
        calls.append(("screen", goal, private, inferred_target))
        return "Done"

    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": text})))
    monkeypatch.setattr(hosted, "ensure_openai_consent", consent)
    monkeypatch.setattr(hosted.understand, "decide", decide)
    monkeypatch.setattr(hosted, "semantic_target", target)
    monkeypatch.setattr(hosted.local_actions, "focus_app", focus)
    monkeypatch.setattr(hosted.local_actions, "launch_app", launch)
    monkeypatch.setattr(hosted, "ask_screen", ask)
    return calls


@pytest.mark.parametrize(
    "active,running,activation",
    [(True, True, []), (False, True, [("focus", "files")]), (False, False, [("focus", "files"), ("launch", "files")])],
)
def test_activate_once_then_inspect_same_window(monkeypatch, capsys, active, running, activation):
    text = "Open Files and show me only the oldest items"
    goal = "show me only the oldest items"
    calls = setup_request(monkeypatch, text, active=active, running=running)
    assert hosted.main() == 0
    expected = ["consent", ("decide", goal, False), ("target", "files"), *activation]
    if not active:
        expected.append(("target", "files"))
    assert calls == [*expected, ("screen", goal, "pid:42", TARGET)]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["screen_context"] is True


def test_focus_missing_never_launches(monkeypatch):
    calls = setup_request(monkeypatch, "Switch to Calculator then make the digits bigger", running=False)
    assert hosted.main() == 1
    assert calls[-1] == ("focus", "calculator")


@pytest.mark.parametrize(
    "text",
    [
        "Open Files and delete the oldest item",
        "Open Terminal and make things easier to read",
        "Open Files and show me the newest items and export them",
        "Open Calculator and make this easier to read in Firefox",
        "Open Firefox and switch to Spotify",
        "Open Firefox and send this message",
        "Open Firefox and dictate my private text",
        "Open Gmail and make this easier to read",
    ],
)
def test_unsafe_candidate_stops_before_provider_or_activation(monkeypatch, text):
    calls = setup_request(monkeypatch, text)
    assert hosted.main() == 1
    assert calls == []


@pytest.mark.parametrize("decision", ["clarify", "text", "malformed", None])
def test_no_activation_when_classifier_cannot_resolve_goal(monkeypatch, decision):
    calls = setup_request(monkeypatch, "Open Files and show me only the oldest items", decision=decision)
    assert hosted.main() == 1
    assert calls == ["consent", ("decide", "show me only the oldest items", False)]


def test_visual_question_uses_read_only_mode(monkeypatch):
    goal = "what is shown in this window?"
    calls = setup_request(monkeypatch, "Open Calculator and " + goal, decision="screen")
    assert hosted.main() == 0
    assert calls[-1] == ("screen", goal, "", TARGET)
