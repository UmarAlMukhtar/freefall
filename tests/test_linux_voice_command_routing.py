"""Verified, spoken-only correction routing without launching desktop apps."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("command_router", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def router(monkeypatch):
    events = []
    calls = []
    memory = {}
    monkeypatch.setattr(action.dictation, "insert", lambda *_: None)
    monkeypatch.setattr(action.point, "matches", lambda *_: False)
    monkeypatch.setattr(action.point, "click", lambda *_: False)
    monkeypatch.setattr(action.calculator, "calculate", lambda *_: None)
    monkeypatch.setattr(action.spotify, "perform", lambda *_: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_: False)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **kw: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda _: None)
    monkeypatch.setattr(action.command_learning, "recall", lambda text: memory.get(text, text))
    monkeypatch.setattr(
        action.command_learning, "remember", lambda before, after: memory.__setitem__(before, after) or True
    )
    monkeypatch.setattr(action, "hosted", lambda text, *_args, **_kwargs: calls.append(("hosted", text)))

    def media(text, report, **_):
        calls.append(("media", text))
        if text == "pause it":
            report("done", "Playback paused.")
            return True
        return False

    monkeypatch.setattr(action.media, "perform", media)

    def run(text, **kwargs):
        events.clear()
        calls.clear()
        action.dispatch(
            text,
            lambda kind, message, detail="", **metadata: events.append((kind, message, detail, metadata)),
            **kwargs,
        )
        return events, calls

    return run, memory


def test_confirmed_correction_then_only_spoken_reuse(router):
    run, memory = router
    events, calls = run("No, I meant pause it", voice=True, previous_command="paws it")
    assert events[-1][:2] == ("done", "Playback paused.")
    assert "remember" in events[-1][2]
    assert calls == [("media", "pause it")]
    assert memory == {"paws it": "pause it"}
    events, calls = run("paws it", voice=True)
    assert events[-1][:2] == ("done", "Playback paused.")
    assert "saved voice correction" in events[-1][2]
    assert calls == [("media", "pause it")]
    _events, calls = run("paws it")
    assert ("media", "paws it") in calls


def test_failed_correction_does_not_learn(router, monkeypatch):
    run, memory = router

    def media(text, report, **_):
        report("error", "No media playing.")
        return True

    monkeypatch.setattr(action.media, "perform", media)
    events, calls = run("No, I meant pause it", voice=True, previous_command="paws it")
    assert events[-1][0] == "error"
    assert not memory and not calls


@pytest.mark.parametrize(
    ("command", "voice", "previous"),
    [
        ("No, I meant pause it", False, "paws it"),
        ("No, I meant pause it", True, ""),
        ("No, I meant type private message", True, "paws it"),
        ("No, I meant delete all files", True, "paws it"),
        ("No, I meant play my private playlist", True, "paws it"),
    ],
)
def test_corrections_are_local_and_bounded(router, command, voice, previous):
    run, memory = router
    events, calls = run(command, voice=voice, previous_command=previous)
    assert events[-1][0] == "error"
    assert not calls and not memory


def test_local_only_dispatch_never_hosts_correction(router, monkeypatch):
    run, memory = router
    monkeypatch.setattr(action.media, "perform", lambda *_, **kw: False)
    events, calls = run("No, I meant pause it", voice=True, previous_command="paws it")
    assert events[-1][0] == "error"
    assert not calls and not memory


def test_forget_clears_all_stores(router, monkeypatch):
    run, _memory = router
    cleared = []
    for module in (action.command_learning, action.speech_names, action.accent):
        monkeypatch.setattr(module, "forget", lambda module=module: cleared.append(module) or True)
    events, calls = run("forget my corrections", voice=True)
    assert events[-1][0] == "done"
    assert cleared == [action.command_learning, action.speech_names, action.accent]
    assert not calls


def test_explicit_different_local_command_runs_without_learning(router):
    run, memory = router
    events, calls = run("No, I meant pause it", voice=True, previous_command="play it")
    assert events[-1][:2] == ("done", "Playback paused.")
    assert "Applied" in events[-1][2]
    assert calls == [("media", "pause it")]
    assert not memory


def test_playlist_correction_keeps_hosted_disabled(router, monkeypatch):
    run, memory = router
    playlist_calls = []

    def playlist(text, report, hosted_request, *, preferred="", local_only=False):
        playlist_calls.append((text, preferred, local_only))
        hosted_request("This private playlist request must stay local", report)
        return True

    monkeypatch.setattr(action.playlists, "perform", playlist)
    events, calls = run(
        "No, I meant play liked songs playlist", voice=True, previous_command="play it", preferred="spotify"
    )
    assert events[-1][0] == "error"
    assert playlist_calls == [("play liked songs playlist", "spotify", True)]
    assert not memory and not calls
