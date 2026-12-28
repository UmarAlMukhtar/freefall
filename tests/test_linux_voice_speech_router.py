"""Spoken app correction dispatch without desktop or network access."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("speech_router", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.mark.parametrize(
    ("spoken", "expected"),
    [
        ("Ok, open up Spotify", "open Spotify"),
        ("Could you fire up Spotify for me please?", "open Spotify"),
        ("I want you to pull up Spotify if possible.", "open Spotify"),
        ("Please start up Visual Studio Code.", "open Visual Studio Code."),
        ("Turn up the volume", "Turn up the volume"),
        ("Open up spot if I", "open spot if I"),
        ("Open up spot if I and play music", "open spot if I and play music"),
        ("Open up my browser", "open browser"),
        ("open my browser and search for Linux", "open my browser and search for Linux"),
        ("open up my browser and search for Linux", "open my browser and search for Linux"),
        ("Open the YouTube app", "Open the YouTube"),
        ("Open up You Tube Music", "open YouTube Music"),
        ("Search You Tube for You Tube Music", "Search You Tube for You Tube Music"),
        ("Open the app called Spotify", "Open Spotify"),
        ("Actually, open Spotify", "open Spotify"),
        ("Actually, dictate Open Up Spotify for me", "dictate Open Up Spotify for me"),
        ("Open Firefox instead", "Open Firefox"),
        ("Don't open up Spotify", "Don't open up Spotify"),
        ("Search for open up Spotify", "Search for open up Spotify"),
        ("Type Open Up Spotify for me", "Type Open Up Spotify for me"),
    ],
)
def test_normalize_spoken(spoken, expected):
    assert action.normalize_spoken(spoken) == expected


def test_compound_normalizes_each_step():
    assert action.compound_commands("open up Spotify and then start up Firefox") == [
        "open spotify",
        "open firefox",
    ]


@pytest.fixture
def router(monkeypatch):
    events = []
    launches = []
    learned = []
    monkeypatch.setattr(action.dictation, "insert", lambda *_: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: None)
    monkeypatch.setattr(action.spotify, "perform", lambda *_: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **kw: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda _: action.local_actions.MissingApp("spoti fy"))
    monkeypatch.setattr(action.speech_names, "recall", lambda _: "")
    monkeypatch.setattr(action.speech_names, "remember", lambda key, target: learned.append((key, target)) or True)
    monkeypatch.setattr(
        action.local_actions,
        "launch_app",
        lambda target: launches.append(target) or action.local_actions.PlaybackTarget("Opened Spotify.", "spotify"),
    )

    def run(text, **kwargs):
        action.dispatch(text, lambda *args, **metadata: events.append((args, metadata)), **kwargs)
        return events[-1]

    return run, launches, learned


def test_spacing_retry_preserves_player(router):
    run, launches, learned = router
    result, metadata = run("Open spoti fy")
    assert result[0] == "done"
    assert metadata == {"player": "spotify"}
    assert launches == ["spotify"]
    assert not learned


@pytest.mark.parametrize("command", ["No, I meant Spotify", "No, I meant the Spotify app", "I meant Spotify please"])
def test_confirmed_correction(router, command):
    run, launches, learned = router
    key = "b" * 64
    result, metadata = run(command, correction_key=key)
    assert result[0] == "done"
    assert metadata == {"player": "spotify"}
    assert launches == ["spotify"]
    assert learned == [(key, "spotify")]


def test_correction_without_context(router):
    run, launches, learned = router
    result, _ = run("No, I meant Spotify")
    assert result[0] == "error"
    assert not launches and not learned


@pytest.mark.parametrize("command", ["play something", "play some music", "put on some music", "play a song"])
def test_generic_play_followup_uses_spotify(router, monkeypatch, command):
    run, launches, _ = router
    commands = []

    def spotify(command, report):
        commands.append(command)
        report("error", "Could not start Spotify playback.")
        return True

    monkeypatch.setattr(action.spotify, "perform", spotify)
    result, _ = run(command, preferred="spotify")
    assert result[0] == "error"
    assert commands == ["play music on Spotify"]
    assert not launches


@pytest.mark.parametrize(
    ("command", "preferred"),
    [("play something", "vlc"), ("play something", ""), ("pause it", "spotify"), ("play on VLC", "spotify")],
)
def test_other_playback_commands_keep_context(router, monkeypatch, command, preferred):
    run, _, _ = router
    commands = []

    def spotify(command, report):
        commands.append(command)
        report("error", "Playback unavailable.")
        return True

    monkeypatch.setattr(action.spotify, "perform", spotify)
    run(command, preferred=preferred)
    assert commands == [command]


def test_spot_if_i_retries_after_missing(router, monkeypatch):
    run, launches, learned = router
    monkeypatch.setattr(action.local_actions, "perform", lambda _: action.local_actions.MissingApp("spot if i"))
    result, metadata = run("Open up spot if I")
    assert result[0] == "done"
    assert metadata == {"player": "spotify"}
    assert launches == ["spotify"]
    assert not learned


@pytest.mark.parametrize(
    "command",
    [
        "Open Spotify, no, open Firefox",
        "Open Spotify, actually, open Firefox",
        "Open Spotify, no, I meant Firefox",
        "Open Spotify, actually, I meant Firefox",
        "Open Spotify, I meant Firefox",
        "Open Spotify, I said Firefox",
    ],
)
def test_contradictory_sequence_is_not_hosted(router, monkeypatch, command):
    run, launches, learned = router
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Ambiguous app sequence reached hosted"))
    monkeypatch.setattr(action.local_actions, "perform", lambda _: pytest.fail("Ambiguous sequence ran locally"))
    result, _ = run(command)
    assert result[0] == "error"
    assert not launches and not learned


def test_noncorrection_no_prefix_keeps_ordinary_routing(router, monkeypatch):
    run, _, _ = router
    monkeypatch.setattr(action.local_actions, "perform", lambda _: "Local answer.")
    result, _ = run("No worries about that")
    assert result == ("done", "Local answer.")
