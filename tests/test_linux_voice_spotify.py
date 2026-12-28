"""Spotify voice commands must select only Spotify and confirm playback."""

from pathlib import Path
import subprocess
import sys

import pytest


VOICE_DIR = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE_DIR))
try:
    import spotify
finally:
    sys.path.remove(str(VOICE_DIR))


@pytest.fixture
def media(monkeypatch):
    replies = []
    calls = []
    reports = []

    def run(argv, **kwargs):
        assert argv[:3] == ["/usr/bin/playerctl", "-p", "spotify"]
        calls.append(tuple(argv[3:]))
        value = replies.pop(0)
        if isinstance(value, Exception):
            raise value
        return subprocess.CompletedProcess(argv, 1 if value is None else 0, stdout=value or "")

    def launch(name):
        calls.append(("launch", name))
        return "Opened Spotify."

    monkeypatch.setattr(spotify.subprocess, "run", run)
    monkeypatch.setattr(spotify.local_actions, "launch_app", launch)
    monkeypatch.setattr(spotify.time, "sleep", lambda seconds: None)

    def perform(text):
        return spotify.perform(text, lambda event, message, detail="": reports.append((event, message, detail)))

    return replies, calls, reports, perform


@pytest.mark.parametrize(
    "command",
    [
        "Play music on Spotify.",
        "Open Spotify and play music",
        "Open Spotify and play music on Spotify",
        "Open Spotify and resume playback",
        "Open Spotify and resume playback on Spotify",
        "Open Spotify and put some music on Spotify",
        "Launch Spotify, then play some music",
        "Open Spotify. Play music.",
        "Please resume Spotify",
        "Start playing songs on Spotify",
        "Open Spotify and play something",
        "Open Spotify and put on some music",
        "Open Spotify and put some music on",
        "Play a song on Spotify",
        "Put some music on Spotify",
        "Play some music on Spot if I",
        "Open Spot if I and play something",
    ],
)
def test_play(command, media):
    replies, calls, reports, perform = media
    replies.extend(["Paused", "", "Paused", "Playing"])
    assert perform(command)
    assert calls == [("status",), ("play",), ("status",), ("status",)]
    assert reports[-1] == ("done", "Spotify is playing.", "")


def test_launch_and_wait(media):
    replies, calls, reports, perform = media
    replies.extend([None, None, "Stopped", "", "Playing"])
    assert perform("play music on Spotify")
    assert calls == [("status",), ("launch", "spotify"), ("status",), ("status",), ("play",), ("status",)]
    assert reports[-1][0] == "done"


def test_no_queue(media):
    replies, calls, reports, perform = media
    replies.extend(["Stopped", "", *(["Stopped"] * 6)])
    assert perform("play music on Spotify")
    assert reports[-1][0] == "error"
    assert "Could not confirm" in reports[-1][1]


def test_no_player_no_false_success(media):
    replies, calls, reports, perform = media
    replies.extend([None] * 13)
    assert perform("open Spotify and play music")
    assert calls.count(("status",)) == 13
    assert calls.count(("launch", "spotify")) == 1
    assert reports[-1][0] == "error"


def test_pause(media):
    replies, calls, reports, perform = media
    replies.extend(["Playing", "", "Paused"])
    assert perform("pause Spotify")
    assert calls == [("status",), ("pause",), ("status",)]
    assert reports[-1] == ("done", "Spotify is paused.", "")


@pytest.mark.parametrize("direction", ["next", "previous"])
def test_change_track(direction, media):
    replies, calls, reports, perform = media
    replies.extend(["Playing", "/track/old", "", "/track/new"])
    assert perform(f"{direction} track on Spotify")
    assert calls == [("status",), ("metadata", "mpris:trackid"), (direction,), ("metadata", "mpris:trackid")]
    assert reports[-1][0] == "done"


def test_skip_without_queue(media):
    replies, calls, reports, perform = media
    replies.extend(["Playing", "/track/current", "", *(["/track/current"] * 6)])
    assert perform("next track on Spotify")
    assert reports[-1][0] == "error"


def test_control_never_falls_back_to_another_player(media):
    replies, calls, reports, perform = media
    replies.append(None)
    assert perform("pause Spotify")
    assert calls == [("status",)]
    assert reports[-1][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "play Never Gonna Give You Up on Spotify",
        "play Spotify playlist called chill",
        "search for Spotify",
        "open Spotify",
        "pause music",
        "play music on YouTube",
        "Open Spotify and play a song by Adele",
        "Open Spotify and put on my workout playlist",
        "Open Spotify and play something by Taylor Swift",
        "Play some music on Spot if I and turn up the volume",
        "Put on some music by Adele on Spotify",
        "Open Spotify and play music on YouTube",
        "Open Spotify and resume playback on YouTube",
        "Open Spotify and put some music on YouTube",
        "Open Spotify and play music on Spotify and close the app",
    ],
)
def test_unrelated_or_named_media_commands_are_not_intercepted(command, media):
    _, calls, reports, perform = media
    assert perform(command) is False
    assert not calls
    assert not reports
