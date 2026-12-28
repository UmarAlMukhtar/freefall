"""Channel clarification events are local, bounded and backward-compatible."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("voice_recovery_dispatch", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def clarify(monkeypatch):
    monkeypatch.setattr(action.dictation, "insert", lambda *_: None)
    monkeypatch.setattr(action.command_learning, "recall", lambda text: text)
    monkeypatch.setattr(action.point, "matches", lambda *_: False)
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: None)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_, **__: False)

    def youtube(text, report, _hosted):
        assert text in {"open youtube and play the latest lioness tech tips video", "open YouTube"}
        report("clarify_channel", "Incorrect transcript with a name", "Untrusted detail")
        return True

    monkeypatch.setattr(action.youtube, "perform", youtube)


@pytest.mark.parametrize(
    "backend,context,expected",
    [
        ("local", {"voice": True}, True),
        ("local", {"voice": False}, False),
        ("local", {"voice": True, "_local_only": True}, False),
        ("local", {"voice": True, "screen_context": True}, False),
        ("chatgpt", {"voice": True}, False),
        ("unknown", {"voice": True}, False),
    ],
)
def test_channel_clarification_adapter_is_bounded(monkeypatch, clarify, backend, context, expected):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    events = []
    action.dispatch(
        "open up youtube and play the latest lioness tech tips video",
        lambda *args, **metadata: events.append((args, metadata)),
        **context,
    )
    assert events == [
        (
            ("error", action.youtube.CLARIFY_CHANNEL, action.youtube.CHANNEL_DETAIL),
            {"clarify_channel": True} if expected else {},
        )
    ]


def test_channel_clarification_supports_legacy_callback(monkeypatch, clarify):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    events = []
    action.dispatch("Open up YouTube", lambda *args: events.append(args), voice=True)
    assert events == [("error", action.youtube.CLARIFY_CHANNEL, action.youtube.CHANNEL_DETAIL)]


@pytest.mark.parametrize(
    "backend,event,flag,expected",
    [
        ("local", "error", True, True),
        ("local", "error", 1, False),
        ("chatgpt", "error", True, False),
        ("local", "done", True, False),
    ],
)
def test_channel_clarification_wire_validation(monkeypatch, capsys, backend, event, flag, expected):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    action.emit(event, "Message", clarify_channel=flag)
    reply = json.loads(capsys.readouterr().out)
    assert ("clarify_channel" in reply) is expected
    if expected:
        assert reply["clarify_channel"] is True


def test_normal_youtube_completion_preserves_callback_arguments(monkeypatch, clarify):
    monkeypatch.setattr(
        action.youtube,
        "perform",
        lambda _text, report, _hosted: report("done", "Opened the video.") or True,
    )
    events = []
    action.dispatch("Open up YouTube", lambda *args: events.append(args))
    assert events == [("done", "Opened the video.")]


def test_time_is_answered_without_attempting_channel_clarification(monkeypatch, clarify):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(action.youtube, "perform", lambda *_: pytest.fail("A time request must not try YouTube"))
    events = []
    action.dispatch("What time is it?", lambda *args, **metadata: events.append((args, metadata)), voice=True)
    assert len(events) == 1 and events[0][0][0] == "done"
    assert events[0][1] == {}
