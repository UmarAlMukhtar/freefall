"""Hermetic tests for the text/screen boundaries of the voice backend."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("What is the weather tomorrow?", ("text", "")),
        ("What is on my screen?", ("screen", "")),
        ("What is on my desktop?", ("screen", "")),
        ("What is on this page?", ("screen", "")),
        ("Tell me what is on this page", ("screen", "")),
        ("Tell me what's on my screen", ("screen", "")),
        ("Tell me what's on my desktop", ("screen", "")),
        ("What is on my screen right now", ("screen", "")),
        ("What is the first video on this page", ("screen", "")),
        ("Look at my desktop", ("screen", "")),
        ("Can you view my desktop", ("screen", "")),
        ("Can you see my current desktop?", ("screen", "")),
        ("Can you access my current desktop session?", ("screen", "")),
        ("What is on my current screen?", ("screen", "")),
        ("Can you view my active window?", ("screen", "")),
        ("What is a desktop session?", ("text", "")),
        ("What is the first video on YouTube?", ("text", "")),
        ("Can you see my screen?", ("screen", "")),
        ("Look at this window", ("screen", "")),
        ("Read the current tab", ("screen", "")),
        ("Tell me what you see on my desktop", ("screen", "")),
        ("Describe my desktop", ("screen", "")),
        ("Play the first video on YouTube", ("action", "YouTube")),
        ("Play the first video", ("action", "current app")),
        ("Click on the first video", ("action", "current app")),
        ("Pause this video", ("action", "current app")),
        ("Go back", ("action", "current app")),
        ("Switch to the next tab", ("action", "current app")),
        ("Make this text bold", ("action", "current app")),
        ("Play this video", ("action", "current app")),
        ("What is a desktop environment?", ("text", "")),
        ("Explain desktop environments", ("text", "")),
        ("Go back in time", ("text", "")),
        ("How do I play a video on YouTube?", ("text", "")),
        ("Play music", ("text", "")),
        ("Please look at my screen.", ("screen", "")),
        ("Press the number 2 in the calculator.", ("action", "calculator")),
        ("In Calculator, press two.", ("action", "Calculator")),
        ("Click the plus button", ("action", "current app")),
        ("Could you summarize this text?", ("text", "")),
        ("Look at my screen and tell me what went wrong", ("screen", "")),
        ("Would you please tell me what you see on my screen?", ("screen", "")),
        ("What do you see?", ("screen", "")),
        ("In this app, make the title bold.", ("action", "this app")),
        ("In Calculator, multiply five by six.", ("action", "Calculator")),
        ("In LibreOffice, turn this into a bar chart.", ("action", "LibreOffice")),
        ("In this app, please highlight the heading.", ("action", "this app")),
        ("In Python, how do I make a chart?", ("text", "")),
        ("Can you explain how to create a chart in LibreOffice?", ("text", "")),
        ("Make a chart", ("text", "")),
    ],
)
def test_route(text, expected):
    assert hosted.route(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Click the Delete button",
        "Press send in this app",
        "In Calculator, approve the payment",
        "In this app, create and send a message",
        "In this app, select purchase",
    ],
)
def test_dangerous_actions_are_not_dispatched(text):
    with pytest.raises(hosted.RequestError):
        hosted.route(text)


def test_target_names():
    assert hosted.app_matches("Calculator", ["org.gnome.Calculator", "gnome-calculator"])
    assert hosted.app_matches("this app", ["org.gnome.Calculator"])
    assert hosted.app_matches("LibreOffice", ["libreoffice-calc", "soffice.bin"])
    assert not hosted.app_matches("Calculator", ["fake-calculator-stuff"])
    assert not hosted.app_matches("Firefox", ["org.gnome.Calculator"])
    assert hosted.app_matches("YouTube", ["brave-browser"], "Example - YouTube - Brave")
    assert not hosted.app_matches("YouTube", ["brave-browser"], "Example - Wikipedia - Brave")
    assert not hosted.app_matches("YouTube", ["org.gnome.Calculator"], "YouTube")


def test_consent_required_even_for_text(monkeypatch):
    monkeypatch.setattr(hosted.prompt, "accepted_recipients", lambda path: set())
    with pytest.raises(hosted.RequestError, match="approve sharing"):
        asyncio.run(hosted.ask_text("A question"))


def test_text_answer_does_not_execute_provider_commands(monkeypatch):
    from freefall.providers import chatgpt
    from freefall import config

    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(config, "load_config", lambda: None)
    closed = []

    class FakeProvider:
        async def stream(self, messages, **kwargs):
            assert messages[1].content == "A question"
            assert "cannot operate the computer" in messages[0].content
            assert "images" not in kwargs
            yield "press enter\n"
            yield 'say "Here is the answer."\n'

    async def close_all():
        closed.append(True)

    monkeypatch.setattr(chatgpt, "create", lambda *args: FakeProvider())
    monkeypatch.setattr(chatgpt, "close_all", close_all)
    assert asyncio.run(hosted.ask_text("A question")) == "Here is the answer."
    assert closed == [True]


def test_text_only_does_not_claim_command_execution(monkeypatch):
    from freefall.providers import chatgpt
    from freefall import config

    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(config, "load_config", lambda: None)

    class FakeProvider:
        async def stream(self, messages, **kwargs):
            yield "press enter\n"

    async def close_all():
        pass

    monkeypatch.setattr(chatgpt, "create", lambda *args: FakeProvider())
    monkeypatch.setattr(chatgpt, "close_all", close_all)
    with pytest.raises(hosted.RequestError):
        asyncio.run(hosted.ask_text("A question"))


def test_screen_client_still_needs_verified_recipients(monkeypatch):
    stopped = []
    launched = []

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

    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="unverified"))
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *a, **kw: launched.append(a))
    with pytest.raises(hosted.RequestError, match="verify"):
        hosted.ask_screen("What is on my screen?")
    assert stopped == [True]
    assert not launched


def test_screen_action_uses_native_client_and_shortcut(monkeypatch):
    launched = []
    events = []

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {"FREEFALL_OWNER_TOKEN": "test-token"}

        def stop(self):
            pass

    class Native:
        returncode = 0

        def poll(self):
            return 0

    monkeypatch.setattr(hosted, "emit", lambda *args: events.append(args))
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.prompt, "accepted_recipients", lambda path: {"OpenAI"})
    probe = "\n".join(
        [hosted.prompt.BRAIN_VERIFIED, hosted.prompt.HOSTED_TO + "OpenAI (planner)", hosted.prompt.NO_SCREEN_SENT]
    )
    monkeypatch.setattr(hosted.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=probe))

    def launch(argv, **kwargs):
        launched.append(argv)
        assert kwargs["env"]["FREEFALL_OWNER_TOKEN"] == "test-token"
        return Native()

    def output(proc, callback):
        callback(
            "Your desktop did not say which keys stop Freefall. Press your stop shortcut once now to "
            "confirm it (waiting 30 s). On Hyprland, bind keys to the global shortcut ai.freefall.app:freefall-stop.",
            0,
        )
        callback(hosted.prompt.STOP_CONFIRMED, 1)
        return ("say: Done.\n", "")

    monkeypatch.setattr(hosted.subprocess, "Popen", launch)
    monkeypatch.setattr(hosted.prompt, "client_output", output)
    assert hosted.ask_screen("Press two", "pid:42") == "Done."
    assert launched[0][-4:] == ["--mode", "background", "--private", "pid:42"]
    assert any("Press Super+Shift+F11 now" in event[2] for event in events)
    assert any(event[1] == "Working in the selected app" for event in events)
