"""Single-turn conversational context transport remains restricted to local voice."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("chat_transport", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)

TURN = {"question": "What is a nebula?", "answer": "A cloud in space."}
FOLLOWUP = "Explain that in simpler words"


@pytest.mark.parametrize(
    "backend,voice,turn,expected",
    [
        ("local", True, TURN, TURN),
        ("local", False, TURN, None),
        ("chatgpt", True, TURN, None),
        ("unknown", True, TURN, None),
        ("local", True, {"question": "Hello"}, None),
        ("local", True, {"question": "Hello", "answer": "A" * 401}, None),
    ],
)
def test_main_validates_single_turn(monkeypatch, backend, voice, turn, expected):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    calls = []
    monkeypatch.setattr(action, "dispatch", lambda text, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(
        action.sys, "stdin", io.StringIO(json.dumps({"text": FOLLOWUP, "voice": voice, "conversation": turn}))
    )
    action.main()
    assert len(calls) == 1
    assert calls[0].get("conversation") == expected
    assert ("conversation" in calls[0]) is (expected is not None)


@pytest.fixture
def route(monkeypatch):
    calls, output = [], []
    monkeypatch.setattr(action.dictation, "insert", lambda *_: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: None)
    monkeypatch.setattr(action.point, "matches", lambda *_: False)
    monkeypatch.setattr(action.point, "click", lambda *_: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda *_: None)
    monkeypatch.setattr(action.command_learning, "recall", lambda text: text)
    monkeypatch.setattr(action, "hosted", lambda text, callback, **kwargs: calls.append((text, kwargs)))

    def run(command, **context):
        action.dispatch(command, lambda *args, **kwargs: output.append(args), **context)
        return calls, output

    return run


@pytest.mark.parametrize(
    "backend,context,expected",
    [
        ("local", {"voice": True}, {"conversation": TURN}),
        ("local", {"voice": False}, {}),
        ("chatgpt", {"voice": True}, {}),
        ("local", {"voice": True, "screen_context": True}, {"screen_context": True}),
    ],
)
def test_dispatch_applies_conversation_gate(monkeypatch, route, backend, context, expected):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    calls, _ = route(FOLLOWUP, conversation=TURN, **context)
    assert calls == [(FOLLOWUP, expected)]


@pytest.mark.parametrize("command", ["Open Files and click reload", "Open Files and show me only the oldest items"])
def test_explicit_app_goal_has_no_conversation(monkeypatch, route, command):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    calls, _ = route(command, voice=True, conversation=TURN)
    assert calls == [(command, {})]


def test_private_dictation_and_local_only_are_excluded(monkeypatch, route):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    calls, output = route("Type hello world", voice=True, conversation=TURN)
    assert not calls and output[-1][0] == "error"
    calls, output = route(FOLLOWUP, voice=True, conversation=TURN, _local_only=True)
    assert not calls and output[-1][0] == "error"


@pytest.mark.parametrize(
    "backend,event,context,expected_turn,expected_flag",
    [
        ("local", {"event": "done", "local_chat": True}, {}, TURN, True),
        ("chatgpt", {"event": "done", "local_chat": True}, {}, None, False),
        ("local", {"event": "error", "local_chat": True}, {}, TURN, False),
        ("local", {"event": "done", "local_chat": True, "screen_context": True}, {}, TURN, False),
        ("local", {"event": "done", "local_chat": True}, {"screen_context": True}, None, False),
        ("local", {"event": "done", "local_chat": True}, {"youtube_target": (42, "0xab")}, None, False),
        ("local", {"event": "done", "local_chat": False}, {}, TURN, False),
    ],
)
def test_child_transport_only_relays_qualified_local_chat(
    monkeypatch, capsys, backend, event, context, expected_turn, expected_flag
):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    requests = []

    class Input:
        def write(self, value):
            requests.append(json.loads(value))

        def close(self):
            pass

    class Process:
        stdin = Input()
        stdout = io.StringIO(json.dumps({"text": "Response", **event}) + "\n")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    action.hosted(FOLLOWUP, conversation=TURN, **context)
    assert requests[0].get("conversation") == expected_turn
    assert ("conversation" in requests[0]) is (expected_turn is not None)
    reply = json.loads(capsys.readouterr().out)
    assert reply.get("local_chat", False) is expected_flag
    assert ("local_chat" in reply) is expected_flag


@pytest.mark.parametrize(
    "backend,personal,expected",
    [
        ("local", True, {"personal": True}),
        ("local", False, {}),
        ("chatgpt", True, {}),
    ],
)
def test_personal_flag_only_reaches_ordinary_local_chat(monkeypatch, route, backend, personal, expected):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    calls, _ = route(FOLLOWUP, personal=personal)
    assert calls == [(FOLLOWUP, expected)]


def test_explicit_memory_request_is_local_only(monkeypatch, route):
    import personal_memory

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    memory_calls = []
    monkeypatch.setattr(
        personal_memory,
        "handle",
        lambda text, **kwargs: memory_calls.append((text, kwargs)) or "Saved memory.",
    )
    calls, output = route("Please remember that I like tea", personal=True)
    assert not calls
    assert memory_calls == [("remember that I like tea", {"auto": True})]
    assert output == [("done", "Saved memory.")]


@pytest.mark.parametrize("backend,personal", [("local", False), ("chatgpt", True)])
def test_memory_request_needs_personal_local_authorization(monkeypatch, route, backend, personal):
    import personal_memory

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    monkeypatch.setattr(personal_memory, "handle", lambda *_a, **_kw: pytest.fail("Unauthorized memory access"))
    calls, output = route("What is my name?", personal=personal)
    assert not calls
    assert output[-1][0] == "error" and "Voice access to memory" in output[-1][1]


def test_explicit_history_request_is_local_only(monkeypatch, route):
    import chat_history

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    calls_to_history = []
    monkeypatch.setattr(chat_history, "handle", lambda text: calls_to_history.append(text) or "Local history result.")
    calls, output = route("What did we talk about tea?", personal=True)
    assert not calls
    assert calls_to_history == ["What did we talk about tea?"]
    assert output == [("done", "Local history result.")]


def test_unsupported_memory_request_does_not_reach_host(monkeypatch, route):
    import personal_memory

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(personal_memory, "handle", lambda *_a, **_kw: None)
    calls, output = route("Remember to open a browser tomorrow", personal=True)
    assert not calls and output[-1][0] == "error"


def test_main_rejects_nonboolean_personal_flag(monkeypatch, capsys):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(action, "dispatch", lambda *_a, **_kw: pytest.fail("Invalid metadata was dispatched"))
    monkeypatch.setattr(action.sys, "stdin", io.StringIO(json.dumps({"text": FOLLOWUP, "personal": 1})))
    action.main()
    assert json.loads(capsys.readouterr().out)["event"] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "What's my favourite drink?",
        "What is my preferred editor?",
        "How should you address me?",
        "What should you call me?",
        "What is my project named?",
        "What do I like?",
        "Do you remember my favorite drink?",
        "Do you remember my project?",
        "Do you remember what I study?",
        "Do you remember what I like?",
        "What do you know about me?",
        "Can you tell me my favorite drink?",
        "What are my preferences?",
        "What do I study?",
        "What am I studying?",
        "What am I learning?",
        "My project is called Atlas.",
        "I am studying mathematics.",
        "Search my conversations for tea.",
        "What was our last conversation?",
        "What did we discuss about tea?",
    ],
)
def test_personal_recall_requests_never_fall_back_to_hosted(monkeypatch, route, command):
    import chat_history
    import personal_memory

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    local_calls = []
    monkeypatch.setattr(
        personal_memory, "handle", lambda text, **kwargs: local_calls.append(("memory", text)) or "Found."
    )
    monkeypatch.setattr(chat_history, "handle", lambda text: local_calls.append(("history", text)) or "Found.")
    calls, output = route(command, personal=True)
    assert not calls
    assert len(local_calls) == 1
    assert output[-1] == ("done", "Found.")

    calls, output = route(command, personal=False)
    assert not calls
    assert len(local_calls) == 1
    assert output[-1][0] == "error"


def test_legacy_correction_reset_bypasses_personal_gate(monkeypatch, route):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(action.command_learning, "forget", lambda: True)
    monkeypatch.setattr(action.speech_names, "forget", lambda: True)
    monkeypatch.setattr(action.accent, "forget", lambda: True)
    calls, output = route("Forget my corrections", personal=False)
    assert not calls and output[-1] == ("done", "Forgot your voice corrections.")


def test_sensitive_memory_question_never_reaches_provider(monkeypatch, route):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    for personal in (False, True):
        calls, output = route("Do you remember my password?", personal=personal)
        assert not calls
        assert output[-1][0] == "error"
        assert "password" not in output[-1][1].lower()
