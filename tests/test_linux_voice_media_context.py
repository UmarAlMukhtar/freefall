"""Contextual desktop media requests select and confirm a single session."""

from pathlib import Path
import json
import subprocess
import sys

import pytest


VOICE_DIR = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE_DIR))
try:
    import media
finally:
    sys.path.remove(str(VOICE_DIR))


@pytest.fixture
def desktop(monkeypatch):
    players = {}
    tracks = {}
    actions = []
    reports = []
    focused = {}
    mutate = [True]

    def run(argv, **kwargs):
        assert kwargs["timeout"] <= 2
        if argv == ("/usr/bin/playerctl", "-l"):
            result = "\n".join(players)
        elif argv == ("/usr/bin/hyprctl", "activewindow", "-j"):
            result = json.dumps(focused)
        else:
            assert argv[:2] == ("/usr/bin/playerctl", "-p")
            name, command = argv[2:4]
            assert name in players
            assert name.casefold().removeprefix("org.mpris.mediaplayer2.").split(".")[0] not in {
                "playerctld",
                "playerctl",
                "mpris-proxy",
                "proxy",
                "mpris_proxy",
            }
            assert not name.startswith("_")
            if command == "status":
                result = players[name]
            elif command == "metadata":
                assert argv[4:] == ("mpris:trackid",)
                result = tracks.get(name, "/track/1")
            else:
                assert command in {"play", "pause", "next", "previous"}
                actions.append((name, command))
                if mutate[0]:
                    if command in {"pause", "play"}:
                        players[name] = "Paused" if command == "pause" else "Playing"
                    else:
                        tracks[name] = "/track/2"
                result = ""
        return subprocess.CompletedProcess(argv, 0, stdout=result)

    def perform(text, preferred=""):
        def report(event, message, detail="", **kwargs):
            reports.append((event, kwargs.get("player")))

        return media.perform(text, report, preferred=preferred)

    monkeypatch.setattr(media.subprocess, "run", run)
    monkeypatch.setattr(media.time, "sleep", lambda _: None)
    return players, actions, reports, focused, mutate, perform


def test_pause_resume_explicit_context(desktop):
    players, actions, reports, _, _, perform = desktop
    players.update(spotify="Playing", **{"brave.instance123": "Paused"})
    assert perform("pause it.")
    assert reports[-1] == ("done", "spotify")
    assert perform("play it", preferred="spotify")
    assert actions == [("spotify", "pause"), ("spotify", "play")]


def test_ambiguous_or_missing_preferred_resume(desktop):
    players, actions, reports, _, _, perform = desktop
    players.update(spotify="Paused", **{"brave.instance123": "Paused"})
    assert perform("resume it")
    assert reports[-1][0] == "error"
    del players["spotify"]
    assert perform("resume it", preferred="spotify")
    assert reports[-1][0] == "error"
    assert not actions


def test_focus_distinguishes_browser_instance(desktop):
    players, actions, reports, focus, _, perform = desktop
    players.update(spotify="Paused", **{"brave.instance123": "Paused", "brave.instance456": "Paused"})
    focus.update({"class": "brave-browser", "pid": 456})
    assert perform("resume")
    assert actions == [("brave.instance456", "play")]
    assert reports[-1] == ("done", "brave.instance456")


def test_focus_cannot_distinguish_instances_without_pid(desktop):
    players, actions, reports, focus, _, perform = desktop
    players.update(**{"brave.instance123": "Playing", "brave.instance456": "Playing"})
    focus.update({"class": "brave-browser", "pid": 999})
    assert perform("pause")
    assert not actions
    assert reports[-1][0] == "error"


def test_spotify_class_focus(desktop):
    players, actions, _, focus, _, perform = desktop
    players.update(spotify="Paused", **{"firefox.instance123": "Paused"})
    focus.update({"class": "com.spotify.Client"})
    assert perform("resume")
    assert actions == [("spotify", "play")]


def test_single_player_track_confirmed(desktop):
    players, actions, reports, _, _, perform = desktop
    players.update({"firefox.instance444": "Playing", "playerctld": "Playing", "spotify": "Stopped"})
    assert perform("next song")
    assert actions == [("firefox.instance444", "next")]
    assert reports[-1] == ("done", "firefox.instance444")


def test_no_players(desktop):
    _, actions, reports, _, _, perform = desktop
    assert perform("pause")
    assert reports[-1][0] == "error"
    assert not actions


def test_verification_failure_does_not_retry_action(desktop):
    players, actions, reports, _, mutate, perform = desktop
    players["spotify"] = "Playing"
    mutate[0] = False
    assert perform("skip track")
    assert actions == [("spotify", "next")]
    assert reports[-1][0] == "error"


def test_selector_collision_guard(desktop):
    players, actions, reports, _, _, perform = desktop
    players.update(spotify="Playing", **{"spotify.instance10": "Playing"})
    assert perform("pause")
    assert not actions
    assert reports[-1][0] == "error"


@pytest.mark.parametrize(
    "text",
    [
        "pause microphone",
        "pause listening",
        "don’t pause it",
        "should i pause it",
        "play a song on youtube",
        "play despacito",
        "pause spotify",
        "resume my work",
        "the next song is great",
        "skip this step",
        "play the next video on youtube",
    ],
)
def test_unrelated_requests_are_not_consumed(text, desktop):
    _, actions, reports, _, _, perform = desktop
    assert not perform(text)
    assert not actions
    assert not reports


def test_context_required_for_bare_commands(desktop):
    players, actions, _, _, _, perform = desktop
    players["spotify"] = "Paused"
    for command in ("play", "continue", "next", "previous"):
        assert not perform(command)
    assert not actions
    assert perform("play", preferred="spotify")
    assert actions == [("spotify", "play")]


def test_video_specific_control_prefers_focused_browser(desktop):
    players, actions, reports, focus, _, perform = desktop
    players.update(spotify="Playing", **{"brave.instance123": "Playing"})
    focus.update({"class": "brave-browser", "pid": 123})
    assert perform("pause this video", preferred="spotify")
    assert actions == [("brave.instance123", "pause")]
    assert reports[-1] == ("done", "brave.instance123")


def test_video_specific_control_defers_when_focus_unresolved(desktop):
    players, actions, reports, _, _, perform = desktop
    players["spotify"] = "Playing"
    assert not perform("pause this video", preferred="spotify")
    assert not actions
    assert not reports


@pytest.mark.parametrize(
    "value",
    ["'/org/mpris/MediaPlayer2/TrackList/NoTrack'", '"/org/mpris/MediaPlayer2/TrackList/NoTrack"', "", "''", None],
)
def test_missing_track_is_not_verified(value):
    assert media._track_id(value) is None
    assert media._track_id("'/track/1'") == "/track/1"


@pytest.mark.parametrize(
    "proxy",
    [
        "playerctld",
        "playerctl",
        "mpris-proxy",
        "proxy.instance10",
        "mpris_proxy",
        "org.mpris.MediaPlayer2.proxy.instance10",
        "_invalid",
    ],
)
def test_proxy_only_is_never_queried(proxy, desktop):
    players, actions, reports, _, _, perform = desktop
    players[proxy] = "Playing"
    assert perform("pause")
    assert not actions
    assert reports[-1][0] == "error"


def test_proxy_is_ignored_with_spotify(desktop):
    players, actions, reports, _, _, perform = desktop
    players.update(spotify="Playing", **{"mpris-proxy": "Playing"})
    assert perform("pause")
    assert actions == [("spotify", "pause")]
    assert reports[-1] == ("done", "spotify")
