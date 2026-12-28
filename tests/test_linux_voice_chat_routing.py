"""Only successful local conversation replies are eligible for short follow-ups."""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall import providers

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_chat_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)

PREVIOUS = {"question": "Explain photosynthesis", "answer": "Plants convert light into chemical energy."}


def setup_request(monkeypatch, *, text, local=True, extra=None, decision="text"):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local" if local else "chatgpt")
    raw = {"text": text, "conversation": PREVIOUS}
    raw.update(extra or {})
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps(raw)))
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    calls = []

    def infer(text, *, screen_context, unresolved_navigation):
        calls.append(("infer", text, screen_context, unresolved_navigation))
        return decision, (42, "0xabc") if decision == "action" else None

    def screen(text, private="", **kwargs):
        calls.append(("screen", text, private))
        return "Done"

    async def answer(text, **kwargs):
        calls.append(("answer", text, kwargs))
        return "A leaf makes sugar."

    monkeypatch.setattr(hosted, "infer_route", infer)
    monkeypatch.setattr(hosted, "ask_screen", screen)
    monkeypatch.setattr(providers, "desk_local", SimpleNamespace(answer=answer), raising=False)
    return calls


@pytest.mark.parametrize("text", ["Why is that?", "Make it shorter.", "Tell me more."])
def test_exact_local_followup_is_text_only(monkeypatch, capsys, text):
    calls = setup_request(monkeypatch, text=text)
    assert hosted.main() == 0
    assert calls == [("answer", text, {"conversation": PREVIOUS})]
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["local_chat"] is True
    assert "screen_context" not in result


def test_other_local_text_keeps_context_after_safe_route(monkeypatch, capsys):
    text = "Explain how leaves absorb sunlight"
    calls = setup_request(monkeypatch, text=text)
    assert hosted.main() == 0
    assert calls == [("infer", text, False, False), ("answer", text, {"conversation": PREVIOUS})]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["local_chat"] is True


@pytest.mark.parametrize(
    "extra",
    [{"screen_context": True}, {"conversation": {"question": "My password is secret", "answer": "Do not reuse"}}],
)
def test_stale_or_sensitive_turn_not_reused(monkeypatch, extra):
    text = "Make it shorter."
    calls = setup_request(monkeypatch, text=text, extra=extra)
    assert hosted.main() == 0
    assert calls[-1] == ("answer", text, {})


def test_inferred_action_does_not_receive_turn_or_mark_chat(monkeypatch, capsys):
    text = "Keep the navigation strip visible"
    calls = setup_request(monkeypatch, text=text, decision="action")
    assert hosted.main() == 0
    assert calls == [("infer", text, False, False), ("screen", text, "pid:42")]
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["screen_context"] is True
    assert "local_chat" not in result


def test_chatgpt_retains_legacy_call_and_metadata(monkeypatch, capsys):
    text = "Why is that?"
    calls = setup_request(monkeypatch, text=text, local=False)

    async def legacy(question):
        calls.append(("legacy", question))
        return "Answer."

    monkeypatch.setattr(hosted, "ask_text", legacy)
    assert hosted.main() == 0
    assert calls == [("infer", text, False, False), ("legacy", text)]
    assert "local_chat" not in json.loads(capsys.readouterr().out.splitlines()[-1])


@pytest.mark.parametrize("text", ["Hello and good morning", "Hi, how are you?", "Who are you and how can you help?"])
def test_exact_smalltalk_with_conjunction_stays_text_only(monkeypatch, text):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(hosted, "semantic_target", lambda *args: pytest.fail("Unexpected screen context"))
    assert hosted.infer_route(text, screen_context=False) == ("text", None)


def test_smalltalk_does_not_authorize_second_action(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    with pytest.raises(hosted.RequestError):
        hosted.infer_route("Hello and delete those files", screen_context=False)


def test_explicit_app_target_only_supplied_to_local_classifier(monkeypatch):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    calls = []

    async def classify(text, **kwargs):
        calls.append((text, kwargs))
        return "action"

    monkeypatch.setattr(providers, "desk_local", SimpleNamespace(classify=classify), raising=False)
    import asyncio

    assert asyncio.run(hosted.understand.decide("show me hexadecimal input", selected_app="calculator")) == "action"
    assert calls == [("show me hexadecimal input", {"screen_context": False, "selected_app": "calculator"})]


@pytest.fixture
def memory_modules(monkeypatch):
    import sys

    events = []

    def facts(text):
        events.append(("facts", text))
        return ["User likes astronomy."]

    def history(text):
        events.append(("history", text))
        return ["A prior conversation concerned planets."]

    def remember(question, answer):
        events.append(("remember", question, answer))
        return True

    monkeypatch.setitem(sys.modules, "personal_memory", SimpleNamespace(retrieve=facts))
    monkeypatch.setitem(sys.modules, "chat_history", SimpleNamespace(retrieve=history, remember=remember))
    return events


def test_authorized_local_personal_text_retrieves_without_republishing(monkeypatch, memory_modules):
    text = "Explain how leaves absorb sunlight"
    calls = setup_request(monkeypatch, text=text, extra={"personal": True})
    assert hosted.main() == 0
    assert calls[-1] == (
        "answer",
        text,
        {"conversation": PREVIOUS, "memories": ["User likes astronomy.", "A prior conversation concerned planets."]},
    )
    assert memory_modules == [("facts", text), ("history", text)]


@pytest.mark.parametrize(
    "extra,decision",
    [({}, "text"), ({"personal": True}, "action"), ({"personal": True, "screen_context": True}, "text")],
)
def test_no_personal_memory_on_ineligible_route(monkeypatch, memory_modules, extra, decision):
    calls = setup_request(monkeypatch, text="Keep the navigation strip visible", extra=extra, decision=decision)
    assert hosted.main() == 0
    assert memory_modules == []
    assert not any(call[0] == "answer" and "memories" in call[-1] for call in calls)


def test_invalid_personal_flag_is_rejected(monkeypatch, memory_modules):
    calls = setup_request(monkeypatch, text="Explain gravity", extra={"personal": "true"})
    assert hosted.main() == 1
    assert calls == memory_modules == []


def test_failed_store_still_returns_answer(monkeypatch):
    import sys

    def unavailable(*args):
        raise OSError("private details")

    monkeypatch.setitem(sys.modules, "personal_memory", SimpleNamespace(retrieve=unavailable))
    monkeypatch.setitem(sys.modules, "chat_history", SimpleNamespace(retrieve=unavailable, remember=unavailable))
    calls = setup_request(monkeypatch, text="Explain gravity", extra={"personal": True})
    assert hosted.main() == 0
    assert calls[-1] == ("answer", "Explain gravity", {"conversation": PREVIOUS})


def test_independent_personal_text_is_remembered(monkeypatch, memory_modules):
    import sys

    monkeypatch.setattr(sys.modules["personal_memory"], "retrieve", lambda question: [])
    monkeypatch.setattr(sys.modules["chat_history"], "retrieve", lambda question: [])
    text = "Explain gravity"
    setup_request(monkeypatch, text=text, extra={"personal": True, "conversation": None})
    assert hosted.main() == 0
    assert memory_modules == [("remember", text, "A leaf makes sugar.")]


def test_sensitive_question_skips_memory(monkeypatch, memory_modules):
    setup_request(monkeypatch, text="Explain what a password means", extra={"personal": True, "conversation": None})
    assert hosted.main() == 0
    assert memory_modules == []


def test_style_only_applies_without_disabling_history(monkeypatch, memory_modules):
    import sys

    monkeypatch.setattr(sys.modules["personal_memory"], "retrieve", lambda question: [])
    monkeypatch.setattr(sys.modules["personal_memory"], "reply_style", lambda: "Use concise replies.", raising=False)
    monkeypatch.setattr(sys.modules["chat_history"], "retrieve", lambda question: [])
    text = "Explain gravity"
    calls = setup_request(monkeypatch, text=text, extra={"personal": True, "conversation": None})
    assert hosted.main() == 0
    assert calls[-1] == ("answer", text, {"reply_style": "Use concise replies."})
    assert memory_modules == [("remember", text, "A leaf makes sugar.")]


def test_reply_style_is_separate_from_retrieved_facts(monkeypatch, memory_modules):
    import sys

    monkeypatch.setattr(sys.modules["personal_memory"], "reply_style", lambda: "Use concise replies.", raising=False)
    text = "Explain gravity"
    calls = setup_request(monkeypatch, text=text, extra={"personal": True})
    assert hosted.main() == 0
    assert calls[-1][-1]["reply_style"] == "Use concise replies."
    assert calls[-1][-1]["memories"] == [
        "User likes astronomy.",
        "A prior conversation concerned planets.",
    ]


def test_style_does_not_enter_app_action(monkeypatch, memory_modules):
    import sys

    monkeypatch.setattr(
        sys.modules["personal_memory"], "reply_style", lambda: pytest.fail("Style accessed for action"), raising=False
    )
    calls = setup_request(
        monkeypatch, text="Keep the navigation strip visible", extra={"personal": True}, decision="action"
    )
    assert hosted.main() == 0
    assert calls[-1][0] == "screen"
    assert memory_modules == []


@pytest.mark.parametrize("text", ["What causes seasons on Earth?", "What is the weather in Kerala?"])
def test_informational_place_can_be_remembered(monkeypatch, capsys, memory_modules, text):
    import sys

    monkeypatch.setattr(sys.modules["personal_memory"], "retrieve", lambda question: [])
    monkeypatch.setattr(sys.modules["chat_history"], "retrieve", lambda question: [])
    calls = setup_request(monkeypatch, text=text, extra={"personal": True, "conversation": None})
    assert hosted.main() == 0
    assert calls[-1] == ("answer", text, {})
    assert memory_modules == [("remember", text, "A leaf makes sugar.")]
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["local_chat"] is True


@pytest.mark.parametrize(
    "text", ["What is available in Firefox?", "What is shown in Blender?", "In Calculator, what are the options?"]
)
def test_explicit_app_qualifier_cannot_receive_chat_memory(monkeypatch, capsys, memory_modules, text):
    calls = setup_request(monkeypatch, text=text, extra={"personal": True})
    assert hosted.main() == 0
    assert calls[-1] == ("answer", text, {})
    assert memory_modules == []
    assert "local_chat" not in json.loads(capsys.readouterr().out.splitlines()[-1])


@pytest.mark.parametrize(
    "text",
    [
        "I want you to have a personality and all",
        "Can you have a dry sense of humour and be concise?",
        "I want you to be more conversational",
        "Please sound natural and respond with humour",
        "Be a little more warm and be direct",
    ],
)
def test_local_character_discussion_does_not_need_desktop_classification(monkeypatch, text):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(hosted, "semantic_target", lambda *args: pytest.fail("Unexpected screen context"))
    assert hosted.infer_route(text, screen_context=False) == ("text", None)


@pytest.mark.parametrize(
    "text",
    [
        "I want you to have a personality and send my messages",
        "Be more conversational and delete these files",
        "Be friendly and open Calculator",
        "Have a dry sense of humour and type my password",
        "Speak more naturally and click that button",
    ],
)
def test_mixed_personality_request_cannot_authorize_desktop_action(monkeypatch, text):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(hosted, "semantic_target", lambda *args: pytest.fail("Unexpected screen context"))
    with pytest.raises(hosted.RequestError):
        hosted.infer_route(text, screen_context=False)
