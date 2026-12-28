"""Local assistant mode has no hosted fallback or recipient disclosure."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from freefall import providers

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_offline_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)


@pytest.fixture
def local(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")

    def forbidden(*args, **kwargs):
        pytest.fail("Local requests must not consult hosted services.")

    monkeypatch.setattr(hosted.prompt, "accepted_recipients", forbidden)
    from freefall.providers import chatgpt

    monkeypatch.setattr(chatgpt, "create", forbidden)
    calls = []

    async def classify(text, *, screen_context):
        calls.append(("classify", text, screen_context))
        return "action"

    async def answer(text):
        calls.append(("answer", text))
        return "Plants turn sunlight into chemical energy."

    fake = SimpleNamespace(classify=classify, answer=answer)
    monkeypatch.setattr(providers, "desk_local", fake, raising=False)
    monkeypatch.setitem(sys.modules, "freefall.providers.desk_local", fake)
    return calls, fake


def test_local_brain_flags_and_labels(local):
    args = hosted.prompt.brain_argv("/python", 5000)
    assert args[args.index("--provider") + 1] == "desk-local:qwen3-vl-2b"
    assert args[args.index("--decider") + 1] == "local"
    assert args[args.index("--stt") + 1] == "off"
    assert "--only-named-hosted" in args
    assert "ChatGPT" not in hosted.prompt.provider_note(True)


def test_local_decision_uses_only_local_callback(local):
    calls, _ = local
    assert asyncio.run(hosted.understand.decide("Make this easier to read", screen_context=True)) == "action"
    assert calls == [("classify", "Make this easier to read", True)]


def test_local_text_uses_only_local_callback(local):
    calls, _ = local
    assert "Plants" in asyncio.run(hosted.ask_text("Explain photosynthesis"))
    assert calls == [("answer", "Explain photosynthesis")]


@pytest.mark.parametrize("value", ["say action", {"mode": "action"}, False, None])
def test_local_classifier_rejects_nonlabels(local, value):
    _, fake = local

    async def classify(*args, **kwargs):
        return value

    fake.classify = classify
    assert asyncio.run(hosted.understand.decide("Make this easier to read")) == "clarify"


@pytest.mark.parametrize("value", [None, "", 'say "Confirmed"', "I opened the window."])
def test_local_answer_cannot_claim_action(local, value):
    _, fake = local

    async def answer(*args, **kwargs):
        return value

    fake.answer = answer
    with pytest.raises(hosted.RequestError):
        asyncio.run(hosted.ask_text("Explain gravity"))


def test_local_unavailable_fails_without_hosted_fallback(local):
    _, fake = local

    async def answer(*args, **kwargs):
        raise OSError("secret diagnostic")

    fake.answer = answer
    with pytest.raises(hosted.RequestError, match="local model server"):
        asyncio.run(hosted.ask_text("Explain gravity"))


def test_unsupported_backend_fails_closed(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "typo")
    with pytest.raises(ValueError, match="Invalid Freefall assistant backend"):
        hosted.prompt.brain_argv("/python", 5000)
    with pytest.raises(hosted.RequestError, match="Invalid Freefall assistant backend"):
        asyncio.run(hosted.ask_text("Explain gravity"))
    assert asyncio.run(hosted.understand.decide("Read the page")) == "clarify"


def test_local_refuses_nonempty_recipient_disclosure(monkeypatch, local):
    calls = []

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {}

        def stop(self):
            calls.append("stopped")

    monkeypatch.setattr(hosted, "remembered_screen_enabled", lambda: False)
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    probe = "\n".join(
        [hosted.prompt.BRAIN_VERIFIED, hosted.prompt.HOSTED_TO + "OpenAI (planner)", hosted.prompt.NO_SCREEN_SENT]
    )
    monkeypatch.setattr(hosted.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=probe))
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *a, **kw: pytest.fail("Unexpected native launch"))
    with pytest.raises(hosted.RequestError, match="Local mode refused"):
        hosted.ask_screen("Read the page")
    assert calls == ["stopped"]


def test_explicit_chatgpt_keeps_existing_route(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "chatgpt")
    args = hosted.prompt.brain_argv("/python", 5000)
    assert args[args.index("--provider") + 1] == "chatgpt:gpt-6-luna"
    assert "--stt" not in args
