"""Voice references to the current display use a fresh consented request."""

import importlib.util
import io
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_screen_context_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)


@pytest.mark.parametrize(
    "text",
    [
        "What is this?",
        "What is happening here?",
        "What am I watching?",
        "Which app is open?",
        "What's playing?",
        "What song is playing?",
        "What song am I listening to?",
        "What video am I watching?",
        "What is this error?",
        "What does this button do?",
        "What is that in the top right?",
        "Read this",
        "Summarize the page",
        "Explain this error",
        "Can you see my screen?",
        "Use my screen",
        "Use my screen to explain the error",
        "Look at my screen and tell me what went wrong",
        "Look at my screen and tell me what is wrong and how to fix it",
        "Look at my screen, what caused the error?",
        "What is on my screen right now",
        "Can you explain the graph on my screen?",
    ],
)
def test_live_screen_question(text):
    assert hosted.route(text) == ("screen", "")


@pytest.mark.parametrize(
    "text",
    [
        "What does it say?",
        "What about the second one?",
        "What about the top result?",
        "Where is that button?",
        "Tell me more",
        "Which button?",
        "And the one on the right?",
        "What about the top right?",
        "Where should I click?",
    ],
)
def test_contextual_followup(text):
    assert hosted.route(text) == ("text", "")
    assert hosted.route(text, screen_context=True) == ("screen", "")


@pytest.mark.parametrize("text", ["What is Python?", "How do I scroll down?", "Make a chart", "Play music"])
def test_context_does_not_enable_unrelated_screen_capture(text):
    assert hosted.route(text, screen_context=True) == ("text", "")


@pytest.mark.parametrize(
    "text",
    [
        "Now, scroll down.",
        "Make it bigger",
        "Click that",
        "Show me the next page",
        "Look at my screen and click the Play button",
        "Now, pause it.",
        "Make it full screen.",
        "Go fullscreen.",
        "Put it in full screen.",
        "Fullscreen.",
        "Leave full screen.",
        "Maximize this window, please.",
        "Change the quality dropdown to 1080p.",
        "Move the playback slider to halfway.",
        "Expand the details section.",
        "Set the video quality to 720p.",
        "Switch to the next chapter.",
        "Can you make the video full-screen?",
        "Please exit full screen.",
        "Maximize this window.",
        "Restore this window.",
        "Expand the comments.",
        "Collapse that panel.",
        "Show the playback controls.",
        "Hide the captions.",
        "Turn on subtitles.",
        "Switch off captions.",
        "Switch to theater view.",
        "Set the playback speed to 1.5x.",
        "Zoom in.",
        "Zoom to fit.",
        "Jump forward ten seconds.",
        "Rewind 10 seconds.",
        "Look at my screen and make it full screen.",
    ],
)
def test_referential_action(text):
    assert hosted.route(text) == ("action", "current app")


@pytest.mark.parametrize(
    "text",
    [
        "Now, click the Purchase button",
        "Look at my screen and click Send",
        "Look at my screen and click reload then type secret text",
        "Click reload and type private text",
        "Look at my screen and tell me what is wrong and then delete it",
        "Look at my screen and tell me what is wrong and then click reload",
        "Look at my screen and tell me what is wrong and delete it",
        "Look at my screen and tell me what is wrong and dictate my private text",
        "Now, dictate my private text",
    ],
)
def test_sensitive_or_compound_actions(text):
    with pytest.raises(hosted.RequestError):
        hosted.route(text, screen_context=True)


@pytest.mark.parametrize(
    ("text", "context", "private"),
    [
        ("What is this?", False, ""),
        ("What does it say?", True, ""),
        ("Now, pause it.", False, "pid:42"),
        ("Make it full screen.", False, "pid:42"),
        ("Can you expand the comments?", False, "pid:42"),
        ("Look at my screen and turn on subtitles", False, "pid:42"),
        ("Look at my screen and click the Play button", False, "pid:42"),
    ],
)
def test_main_routes_to_native_screen_with_fresh_target(monkeypatch, capsys, text, context, private):
    calls = []
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": text, "screen_context": context})))
    monkeypatch.setattr(hosted, "semantic_target", lambda app: calls.append(app) or (42, "0xabc"))
    monkeypatch.setattr(
        hosted,
        "ask_screen",
        lambda request, target="", **scope: calls.append((request, target, scope)) or "Done.",
    )
    assert hosted.main() == 0
    if private:
        assert calls == [
            "current app",
            (text, private, {"inferred_target": (42, "0xabc"), "inferred_app": "current app"}),
        ]
    else:
        assert calls == [(text, "", {})]
    assert json.loads(capsys.readouterr().out)["screen_context"] is True


@pytest.mark.parametrize("context", [None, 0, "true", {}, []])
def test_main_rejects_invalid_context(monkeypatch, capsys, context):
    monkeypatch.setattr(
        hosted.sys, "stdin", io.StringIO(json.dumps({"text": "What is this?", "screen_context": context}))
    )
    monkeypatch.setattr(hosted, "ask_screen", lambda *args: pytest.fail("Unexpected screen sharing"))
    assert hosted.main() == 1
    event = json.loads(capsys.readouterr().out)
    assert event["event"] == "error"
    assert "screen_context" not in event


def test_failed_screen_sharing_does_not_emit_context(monkeypatch, capsys):
    def fail(*args):
        raise hosted.RequestError("Sharing declined.")

    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO('{"text": "What is this?"}'))
    monkeypatch.setattr(hosted, "ask_screen", fail)
    assert hosted.main() == 1
    event = json.loads(capsys.readouterr().out)
    assert event["event"] == "error"
    assert "screen_context" not in event


@pytest.mark.parametrize(
    "text",
    [
        "How do I make it full screen?",
        "How do I turn on subtitles?",
        "Turn on the lights",
        "Switch on the oven",
        "Make a full screen image",
        "Show me a picture of the moon",
        "Expand the argument",
        "Set the alarm to 7am",
        "Move the slider to write my essay",
        "Change the quality dropdown to send me an email",
        "Make a chapter",
        "Make it a full screen story",
        "Go to college",
        "Go back in time",
        "Enter 1234 in Brave",
        "Put a note in Bob",
        "In Brave, enter 1234",
        "In Brave enter 1234",
        "Seek forgiveness in prayer",
        "Put this in an email",
    ],
)
def test_view_commands_do_not_route_unrelated_requests(text):
    assert hosted.route(text) == ("text", "")
    assert hosted.route(text, screen_context=True) == ("text", "")


@pytest.mark.parametrize(
    "text",
    [
        "Make it full screen in YouTube",
        "Turn on captions in YouTube",
        "Exit full screen on YouTube",
        "In YouTube exit full screen",
        "In YouTube, exit full screen",
        "Go fullscreen in YouTube",
        "Put it in full screen in YouTube",
        "Change the quality dropdown to 1080p in YouTube",
        "In YouTube, zoom out",
    ],
)
def test_view_command_explicit_app_target(text):
    assert hosted.route(text) == ("action", "YouTube")


@pytest.mark.parametrize(
    "text",
    [
        "Look at my screen and make it full screen then delete it",
        "Look at my screen and hide controls and send a message",
        "In Terminal, zoom out",
        "In YouTube, turn on subtitles and send a message",
    ],
)
def test_view_commands_keep_action_boundaries(text):
    with pytest.raises(hosted.RequestError):
        hosted.route(text)


def test_main_view_operation_checks_app_before_capture(monkeypatch, capsys):
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO('{"text":"Make it full screen."}'))

    def blocked(app):
        assert app == "current app"
        raise hosted.RequestError("Freefall cannot control this application by voice.")

    monkeypatch.setattr(hosted, "active_target", blocked)
    monkeypatch.setattr(hosted, "ask_screen", lambda *args: pytest.fail("Unexpected screen sharing"))
    assert hosted.main() == 1
    assert json.loads(capsys.readouterr().out)["event"] == "error"
