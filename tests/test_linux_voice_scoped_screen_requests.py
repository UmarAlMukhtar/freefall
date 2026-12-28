"""Scope natural screen instructions without changing ordinary chat."""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_scoped_screen_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)


@pytest.mark.parametrize(
    ("text", "app"),
    [
        ("On YouTube, turn on captions", "YouTube"),
        ("On YouTube turn on captions", "YouTube"),
        ("In YouTube, click Subscriptions", "YouTube"),
        ("On Calculator press 7", "Calculator"),
        ("On the current screen, click the first button", "current screen"),
        ("On my screen press the left button", "my screen"),
        ("On Firefox, zoom out", "Firefox"),
        ("On MyEditor, click the settings icon", "MyEditor"),
    ],
)
def test_scoped_actions_keep_named_target(monkeypatch, capsys, text, app):
    assert hosted.route(text) == ("action", app)
    calls = []

    def target(requested=""):
        calls.append(("target", requested))
        return 42, "0xabc"

    def ask(request, private, *, inferred_target, inferred_app):
        calls.append(("screen", request, private, inferred_target, inferred_app))
        return "Done."

    monkeypatch.setattr(hosted, "semantic_target", target)
    monkeypatch.setattr(hosted, "ask_screen", ask)
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": text, "personal": True})))
    assert hosted.main() == 0
    assert calls == [
        ("target", app),
        ("screen", text, "pid:42", (42, "0xabc"), app),
    ]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["screen_context"] is True


@pytest.mark.parametrize(
    "text",
    [
        "On Earth, what causes gravity?",
        "On Earth, calculate the average speed of the orbit",
        "On Sundays, how do I plan my meals?",
        "On a personal note, how are you?",
        "On YouTube, how do I turn on captions?",
        "Be more conversational",
        "Tell me about yourself",
    ],
)
def test_ordinary_questions_and_personal_requests_remain_text(text):
    assert hosted.normalize_leading_scope(text) == text
    assert hosted.route(text) == ("text", "")


@pytest.mark.parametrize(
    "text",
    [
        "On YouTube, click purchase",
        "On Terminal, press Enter",
        "On YouTube, turn on captions and send a message",
        "On YouTube, click Sign in",
        "On Calculator press 7 and type my private text",
        "On Calculator, type my private text",
        "On the current screen, approve the payment",
    ],
)
def test_new_scope_cannot_bypass_existing_action_boundaries(text):
    with pytest.raises(hosted.RequestError):
        hosted.route(text)


def test_scoped_unknown_or_different_foreground_stops_before_sharing(monkeypatch, capsys):
    monkeypatch.setattr(
        hosted,
        "focused_window",
        lambda: ({"pid": 42, "address": "0xabc", "title": "My notes"}, ["org.gnome.TextEditor"]),
    )
    monkeypatch.setattr(hosted, "ask_screen", lambda *a, **kw: pytest.fail("Unexpected screen request"))
    for text in ("On Calculator press 7", "On MissingApp, click Settings"):
        monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": text})))
        assert hosted.main() == 1
        assert "Focus the requested application" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("title", "class_name", "valid"),
    [
        ("My favourite video - YouTube - Brave", "brave", True),
        ("A guide to YouTube captions - Brave", "brave", False),
        ("YouTube", "org.gnome.TextEditor", False),
    ],
)
def test_youtube_scope_requires_exact_browser_title(monkeypatch, title, class_name, valid):
    monkeypatch.setattr(
        hosted,
        "focused_window",
        lambda: ({"pid": 42, "address": "0xabc", "class": class_name, "title": title}, [class_name]),
    )
    if valid:
        assert hosted.semantic_target("YouTube") == (42, "0xabc")
    else:
        with pytest.raises(hosted.RequestError, match="Focus"):
            hosted.semantic_target("YouTube")


@pytest.mark.parametrize("state", ["wrong_page", "wrong_window"])
def test_scoped_youtube_rechecks_exact_target_before_native_launch(monkeypatch, state):
    targets = iter([(42, "0xabc"), (42, "0xdef")])
    monkeypatch.setattr(hosted, "semantic_target", lambda requested: next(targets))
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted, "remembered_screen_enabled", lambda: False)
    monkeypatch.setattr(hosted.prompt, "local_backend", lambda: True)
    monkeypatch.setattr(hosted.youtube_view, "foreground_youtube", lambda: state == "wrong_window")
    stopped = []

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {}

        def stop(self):
            stopped.append(True)

    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    probe = "\n".join([hosted.prompt.BRAIN_VERIFIED, hosted.prompt.HOSTED_NONE, hosted.prompt.NO_SCREEN_SENT])
    monkeypatch.setattr(hosted.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=probe))
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected screen capture"))
    with pytest.raises(hosted.RequestError, match="YouTube page|focused window changed"):
        hosted.ask_screen(
            "On YouTube, click Subscriptions",
            "pid:42",
            inferred_target=(42, "0xabc"),
            inferred_app="YouTube",
        )
    assert stopped == [True]
