"""Mocked routing and metadata checks for follow-up voice commands."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("context_dispatch", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def route(monkeypatch):
    events = []

    def report(*args, **metadata):
        events.append((args, metadata))

    monkeypatch.setattr(action.dictation, "insert", lambda _: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda _: None)
    monkeypatch.setattr(action.point, "matches", lambda _: False)
    monkeypatch.setattr(action.point, "click", lambda *_: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda _: None)
    return events, report


@pytest.mark.parametrize(
    "spoken",
    ["Now, pause it.", "Okay, now please pause it.", "Alright, can you pause it.", "Now pause it."],
)
def test_followup_media_normalizes_discourse_markers(route, monkeypatch, spoken):
    events, report = route
    calls = []

    def perform(text, callback, *, preferred):
        calls.append((text, preferred))
        callback("done", "Paused.", player="spotify")
        return True

    monkeypatch.setattr(action.media, "perform", perform)
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected hosted fallback"))
    action.dispatch(spoken, report, preferred="spotify", screen_context=True)
    assert calls == [("pause it.", "spotify")]
    assert events == [(("done", "Paused.", ""), {"player": "spotify"})]


def test_explicit_spotify_records_target_and_accepts_legacy_callbacks(route, monkeypatch):
    events, report = route

    def spotify(_text, callback):
        callback("done", "Spotify is playing.")
        return True

    monkeypatch.setattr(action.spotify, "perform", spotify)
    action.dispatch("Now play Spotify", report)
    assert events == [(("done", "Spotify is playing.", ""), {"player": "spotify"})]
    legacy = []
    action.dispatch("Play Spotify", lambda *args: legacy.append(args))
    assert legacy == [("done", "Spotify is playing.", "")]


def test_screen_context_is_forwarded_only_to_hosted_request(route, monkeypatch):
    events, report = route
    calls = []

    def hosted(text, callback, **metadata):
        calls.append((text, metadata))
        callback("done", "The current tab is about music.")

    monkeypatch.setattr(action, "hosted", hosted)
    action.dispatch("Okay, now what does that say?", report, screen_context=True)
    assert calls == [("what does that say?", {"screen_context": True})]
    assert events == [(("done", "The current tab is about music."), {})]


def test_prefix_does_not_expose_literal_dictation(route, monkeypatch):
    events, report = route
    typed = []
    monkeypatch.setattr(action.dictation, "insert", lambda text: typed.append(text) or "Text inserted.")
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Dictation must remain local"))
    action.dispatch(
        "Now, please type this: Private text, exactly as written.", report, preferred="spotify", screen_context=True
    )
    assert typed == ["dictate Private text, exactly as written."]
    assert events == [(("done", "Text inserted."), {})]


def test_discourse_prefix_does_not_hide_compound_dictation(route, monkeypatch):
    events, report = route
    monkeypatch.setattr(action.dictation, "insert", lambda *_: pytest.fail("Unexpected local action"))
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: pytest.fail("Unexpected local action"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected hosted fallback"))
    action.dispatch("Okay, click reload then now, please type private content", report)
    assert events[0][0][0] == "error"
    assert "private content" not in repr(events)


def test_main_receives_validated_context(monkeypatch):
    calls = []
    monkeypatch.setattr(action, "dispatch", lambda text, **metadata: calls.append((text, metadata)))
    monkeypatch.setattr(
        action.sys, "stdin", io.StringIO('{"text":"pause it","preferred":"spotify","screen_context":true}\n')
    )
    action.main()
    assert calls == [("pause it", {"preferred": "spotify", "screen_context": True})]


@pytest.mark.parametrize("context", [{"preferred": "--all"}, {"preferred": "x" * 121}, {"screen_context": "true"}])
def test_main_rejects_invalid_context(monkeypatch, capsys, context):
    monkeypatch.setattr(action, "dispatch", lambda *_args, **_kwargs: pytest.fail("Invalid request was dispatched"))
    monkeypatch.setattr(action.sys, "stdin", io.StringIO(json.dumps({"text": "pause it", **context})))
    action.main()
    assert json.loads(capsys.readouterr().out)["event"] == "error"


def test_hosted_child_success_relays_screen_context(monkeypatch, capsys):
    requests = []

    class Input:
        def write(self, value):
            requests.append(json.loads(value))

        def close(self):
            pass

    class Process:
        stdin = Input()
        stdout = io.StringIO(json.dumps({"event": "done", "text": "Visible content", "screen_context": True}) + "\n")

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    action.hosted("What is that?", screen_context=True)
    assert requests == [{"text": "What is that?", "screen_context": True}]
    assert json.loads(capsys.readouterr().out) == {
        "event": "done",
        "text": "Visible content",
        "detail": "",
        "screen_context": True,
    }


def test_spoken_trailing_polite_media_marker(route, monkeypatch):
    events, report = route
    calls = []

    def perform(text, callback, *, preferred):
        calls.append((text, preferred))
        callback("done", "Paused.", player="spotify")
        return True

    monkeypatch.setattr(action.media, "perform", perform)
    action.dispatch("Now, pause it please.", report, preferred="spotify")
    assert calls == [("pause it", "spotify")]
    assert events == [(("done", "Paused.", ""), {"player": "spotify"})]


@pytest.mark.parametrize(
    "value",
    ["playerctld", "playerctl", "mpris-proxy", "proxy", "mpris_proxy.instance7", "org.mpris.MediaPlayer2.Playerctld"],
)
def test_invalid_proxy_player_identifiers(value):
    assert not action.valid_player(value)


@pytest.mark.parametrize("command", ["Open Spotify", "Switch to Spotify"])
def test_successful_local_application_reports_explicit_target(route, monkeypatch, command):
    events, report = route
    local_result = action.local_actions.PlaybackTarget("Application ready.", "spotify")
    monkeypatch.setattr(action.local_actions, "perform", lambda _: local_result)
    action.dispatch(command, report)
    assert events == [(("done", "Application ready.", ""), {"player": "spotify"})]


def test_result_prose_does_not_supply_player_metadata(route, monkeypatch):
    events, report = route
    monkeypatch.setattr(action.local_actions, "perform", lambda _: "Opened Spotify.")
    action.dispatch("Open editor", report)
    assert events == [(("done", "Opened Spotify."), {})]


def test_verified_spotify_focus_returns_target(monkeypatch):
    window = {
        "pid": os.getpid(),
        "address": "0x1234",
        "class": "com.spotify.Client",
        "initialClass": "com.spotify.Client",
        "mapped": True,
    }

    def run(argv, **kwargs):
        if argv[1] == "clients":
            return subprocess.CompletedProcess(argv, 0, json.dumps([window]))
        if argv[1] == "dispatch":
            assert argv == ["/usr/bin/hyprctl", "dispatch", "focuswindow", "address:0x1234"]
            return subprocess.CompletedProcess(argv, 0)
        assert argv[1] == "activewindow"
        return subprocess.CompletedProcess(argv, 0, json.dumps(window))

    monkeypatch.setattr(action.local_actions.subprocess, "run", run)
    result = action.local_actions.focus_app("spotify")
    assert result == "Focused spotify."
    assert result.player == "spotify"
