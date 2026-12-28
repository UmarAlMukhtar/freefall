"""Check the internal YouTube watch-window handoff to the hosted subprocess."""

import importlib.util
import io
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("youtube_handoff_action", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def events(monkeypatch):
    monkeypatch.setattr(action.dictation, "insert", lambda _: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda _: None)
    monkeypatch.setattr(action.point, "matches", lambda _: False)
    monkeypatch.setattr(action.point, "click", lambda *_: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_: False)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda _: None)
    return []


@pytest.mark.parametrize("screen_context", [False, True])
@pytest.mark.parametrize("watch_id", [None, "aBc_012-XYZ"])
def test_dispatch_routes_internal_youtube_target(monkeypatch, events, screen_context, watch_id):
    target = (1100, "0xaaBc")
    calls = []
    command = (
        "In YouTube, click the Full screen button on the video player"
        if watch_id
        else "Play the current YouTube video."
    )

    def youtube(_text, callback, hosted_request):
        context = {"youtube_target": target}
        if watch_id is not None:
            context["youtube_watch_id"] = watch_id
        hosted_request(command, callback, **context)
        return True

    def hosted(text, callback, **metadata):
        calls.append((text, metadata))
        callback("done", "Video playing.")

    monkeypatch.setattr(action.youtube, "perform", youtube)
    monkeypatch.setattr(action, "hosted", hosted)
    action.dispatch("Play the first YouTube video", lambda *args: events.append(args), screen_context=screen_context)
    metadata = {"youtube_target": target}
    if watch_id is not None:
        metadata["youtube_watch_id"] = watch_id
    if screen_context:
        metadata["screen_context"] = True
    assert calls == [(command, metadata)]
    assert events == [("done", "Video playing.")]


@pytest.mark.parametrize("watch_id", [None, "aBc_012-XYZ"])
def test_local_only_guard_rejects_internal_handoff(monkeypatch, events, watch_id):
    def youtube(_text, callback, hosted_request):
        context = {"youtube_target": (1100, "0xab")}
        command = "Play the current YouTube video."
        if watch_id is not None:
            context["youtube_watch_id"] = watch_id
            command = "In YouTube, click the Full screen button on the video player"
        hosted_request(command, callback, **context)
        return True

    monkeypatch.setattr(action.youtube, "perform", youtube)
    monkeypatch.setattr(action, "hosted", lambda *_args, **_kwargs: pytest.fail("Unexpected hosted fallback"))
    action.dispatch("Play the first YouTube video", lambda *args: events.append(args), _local_only=True)
    assert events[0][0] == "error"


@pytest.mark.parametrize(
    "target",
    [
        (True, "0xab"),
        (1, "0xab"),
        (0, "0xab"),
        ("22", "0xab"),
        (22, "0x"),
        (22, "0xab\n"),
        (22, "abc"),
        (22,),
        [22, "0xab"],
    ],
)
def test_malformed_youtube_target_blocks_hosted_child(monkeypatch, target):
    events = []
    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("Unexpected subprocess"))
    action.hosted("Play the current YouTube video.", lambda *args: events.append(args), youtube_target=target)
    assert events == [("error", "Could not verify the YouTube window.")]


@pytest.mark.parametrize(
    ("target", "watch_id"),
    [
        (None, "aBc_012-XYZ"),
        ((1100, "0xab"), ""),
        ((1100, "0xab"), "aBc_012-XY"),
        ((1100, "0xab"), "aBc_012-XYZ0"),
        ((1100, "0xab"), "aBc+012-XYZ"),
        ((1100, "0xab"), "aBc_012-XYZ\n"),
        ((1100, "0xab"), 12345678901),
    ],
)
def test_malformed_or_unbound_watch_id_blocks_hosted_child(monkeypatch, target, watch_id):
    events = []
    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("Unexpected subprocess"))
    action.hosted(
        "In YouTube, click the Full screen button on the video player",
        lambda *args: events.append(args),
        youtube_target=target,
        youtube_watch_id=watch_id,
    )
    assert events == [("error", "Could not verify the YouTube video.")]


def test_watch_id_cannot_be_attached_to_ordinal_playback(monkeypatch):
    events = []
    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("Unexpected subprocess"))
    action.hosted(
        "Play the current YouTube video.",
        lambda *args: events.append(args),
        youtube_target=(1100, "0xab"),
        youtube_watch_id="aBc_012-XYZ",
    )
    assert events == [("error", "Could not verify the YouTube video.")]


@pytest.mark.parametrize(
    ("target", "watch_id"),
    [(None, None), ((1100, "0xaBc"), None), ((1100, "0xaBc"), "aBc_012-XYZ")],
)
def test_hosted_pipe_metadata_does_not_leak_to_report(monkeypatch, target, watch_id):
    requests = []

    class Input:
        def write(self, value):
            requests.append(json.loads(value))

        def close(self):
            pass

    class Process:
        def __init__(self):
            self.stdin = Input()
            self.stdout = io.StringIO(
                json.dumps(
                    {
                        "event": "done",
                        "text": "Video playing.",
                        "screen_context": True,
                        "youtube_target": [1100, "0xaBc"],
                        "youtube_watch_id": "aBc_012-XYZ",
                    }
                )
                + "\n"
            )

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(action.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    events = []
    command = "In YouTube, click the Full screen button on the video player" if watch_id else "Play a video."
    action.hosted(
        command,
        lambda *args, **kwargs: events.append((args, kwargs)),
        screen_context=True,
        youtube_target=target,
        youtube_watch_id=watch_id,
    )
    expected = {"text": command, "screen_context": True}
    if target:
        expected["youtube_target"] = list(target)
    if watch_id is not None:
        expected["youtube_watch_id"] = watch_id
    assert requests == [expected]
    assert events == [(("done", "Video playing.", ""), {"screen_context": True})]
    action.hosted("Play a video.", lambda *args, **kwargs: None)
    assert requests[-1] == {"text": "Play a video."}


def test_external_request_cannot_supply_youtube_target(monkeypatch):
    calls = []
    monkeypatch.setattr(action, "dispatch", lambda text, **context: calls.append((text, context)))
    monkeypatch.setattr(
        action.sys,
        "stdin",
        io.StringIO(
            json.dumps({"text": "Play a video", "youtube_target": [1100, "0xaBc"], "youtube_watch_id": "aBc_012-XYZ"})
        ),
    )
    action.main()
    assert calls == [("Play a video", {"preferred": "", "screen_context": False})]
