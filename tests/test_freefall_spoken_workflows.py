"""Regression checks for mid-request pauses and wake confirmation."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys
import struct
from threading import Event
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))


SOURCE = VOICE / "listener.py"
SPEC = spec_from_file_location("freefall_unfinished_voice", SOURCE)
assert SPEC is not None and SPEC.loader is not None
voice = module_from_spec(SPEC)
SPEC.loader.exec_module(voice)


class Spotter:
    def reset(self):
        pass


class Transcriber:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def start(self):
        pass

    def ask(self, pcm):
        self.calls.append(pcm)
        return next(self.replies)


class Worker:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.calls = []

    def discard(self):
        pass

    def submit(self, pcm, _ask):
        self.calls.append(pcm)
        job = SimpleNamespace(done=Event(), failed=False, text=next(self.replies))
        job.done.set()
        job.result = lambda: job.text
        return job


@pytest.fixture
def events(monkeypatch):
    result = []
    monkeypatch.setattr(voice, "emit", lambda event, **fields: result.append((event, fields)))
    return result


def speech(amplitude):
    return struct.pack("<h", amplitude) * voice.FRAME_SAMPLES


def frames(recorder, data, count):
    for _ in range(count):
        recorder.feed(data)


@pytest.mark.parametrize(
    "lead",
    ["", "Please ", "Okay, can you just ", "Okay. Could you just ", "Would you ", "Now, ", "Hey, can you "],
)
@pytest.mark.parametrize("verb", ["open", "open up", "launch", "pull up"])
@pytest.mark.parametrize(
    ("spoken", "title"),
    [
        ("my browser", "browser"),
        ("Brave", "brave"),
        ("my VS Code", "vs code"),
        ("my vscode", "vscode"),
        ("the Calculator app", "calculator"),
    ],
)
def test_spoken_launch_resolves_explicit_target(lead, verb, spoken, title):
    from local_actions import launch_request

    assert launch_request(f"{lead}{verb} {spoken}?") == ("app", title)


@pytest.mark.parametrize(
    ("phrase", "app"),
    [
        ("Okay, can you just open up my... browser", "browser"),
        ("Could you just open up. My browser?", "browser"),
        ("Open. My… VS Code.", "vs code"),
        ("I'd like you to open my browser.", "browser"),
        ("Would you mind opening my browser?", "browser"),
    ],
)
def test_transcriber_punctuation_preserves_launch_target(phrase, app):
    from local_actions import launch_request

    assert launch_request(phrase) == ("app", app)


@pytest.mark.parametrize(
    "phrase",
    [
        "Open browser unless I say stop",
        "Open a password manager",
        "Open open open Brave",
        "Open the folder named Brave",
    ],
)
def test_rejected_launch_never_reaches_desktop_or_planner(monkeypatch, phrase):
    import action

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(action.local_actions, "perform", lambda *_: pytest.fail("Unexpected desktop action"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected planning"))
    received = []
    action.dispatch(phrase, lambda event, *_args, **_kwargs: received.append(event), voice=True)
    assert received == ["error"]


def test_existing_app_reports_focus_without_launch(monkeypatch):
    import local_actions

    def forbidden(*_):
        pytest.fail("An existing editor should not open a second window")

    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture")
    monkeypatch.setattr(local_actions, "_app_window_keys", lambda *_: {"fixture-editor"})
    monkeypatch.setattr(local_actions, "_existing_window", lambda _: ("0x42", 42, 9876))
    editor = SimpleNamespace(launch=forbidden)
    assert local_actions._launch_entry("example.Editor.desktop", "Example Editor", editor) == "Focused Example Editor."


@pytest.mark.parametrize(
    "phrase",
    (
        "Okay, can you just open up my",
        "Can you launch the…",
        "Please open the app called.",
        "Could you start the application named?",
        "Pull up a",
        "Open up... my",
        "Can you just… Open. My.",
    ),
)
@pytest.mark.parametrize("voice", (False, True))
def test_incomplete_launch_stops_before_any_operation(monkeypatch, phrase, voice):
    import action

    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setattr(action.local_actions, "perform", lambda *_: pytest.fail("unexpected desktop action"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("unexpected remote or local planning"))
    events = []
    action.dispatch(phrase, lambda *args, **kwargs: events.append((args, kwargs)), voice=voice)
    assert events == [
        (("error", "Which application should I open?", ""), {"clarify_app": True})
        if voice
        else (("error", "Which application should I open?", ""), {})
    ]


def test_command_continues_after_pause_longer_than_ordinary_endpoint(events):
    pytest.importorskip("numpy")
    prefix = "Hey Freefall, okay, can you just open up my"
    recognizer = Transcriber([])
    worker = Worker([prefix, prefix + " browser"])
    recorder = voice.Listener(Spotter(), recognizer, worker=worker)
    recorder.begin("wake", speech(9000) * 15)
    frames(recorder, speech(10000), 12)
    frames(recorder, voice.ZERO_FRAME, 70)
    assert not any(event == "command" for event, _ in events)
    assert recorder.state == "wake"
    # A weak consonant clears the projected silence without reaching the
    # stronger threshold that resets quiet time.
    frames(recorder, speech(86), 2)
    assert recorder.state == "wake"
    assert recorder.candidate is None
    frames(recorder, speech(13000), 10)
    frames(recorder, voice.ZERO_FRAME, voice.SILENCE_FRAMES)
    assert [fields["text"] for event, fields in events if event == "command"] == [
        "okay, can you just open up my browser"
    ]
    assert speech(10000) * 12 + voice.ZERO_FRAME * 70 + speech(86) * 2 + speech(13000) * 10 in worker.calls[-1]


def test_missing_projection_can_keep_token_and_pcm_for_the_queued_tail(events):
    pytest.importorskip("numpy")
    worker = Worker(["Okay, can you just open up my", "Okay, can you just open up my browser"])
    recorder = voice.Listener(Spotter(), Transcriber([]), worker=worker)
    recorder.token = 73
    start = speech(9000) * 12
    recorder.begin("session", start)
    frames(recorder, speech(10000), 12)
    # This background is too loud to replace with synthetic silence, but
    # falls below the threshold for active speech.
    frames(recorder, speech(86), voice.SILENCE_FRAMES)
    assert recorder.state == "session" and recorder.token == 73
    assert worker.calls == [start + speech(10000) * 12 + speech(86) * voice.SILENCE_FRAMES]
    assert recorder.audio == worker.calls[0]
    assert not any(event == "command" for event, _ in events)
    assert [fields for event, fields in events if event == "wake"] == [{"token": 73}, {"token": 73}]
    frames(recorder, speech(11000), 10)
    frames(recorder, voice.ZERO_FRAME, voice.SILENCE_FRAMES)
    assert ("command", {"text": "Okay, can you just open up my browser", "token": 73}) in events


@pytest.mark.parametrize("quiet, age", [(voice.INCOMPLETE_SILENCE_FRAMES, 0.5), (voice.SILENCE_FRAMES, 8.1)])
def test_incomplete_capture_never_reopens_expired_audio(events, monkeypatch, quiet, age):
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    worker = Worker(["Hey Freefall open my"])
    recorder = voice.Listener(Spotter(), Transcriber([]), worker=worker)
    recorder.begin("wake", speech(9000))
    recorder.last_capture = 100.0 - age
    recorder.quiet = quiet
    recorder.finish()
    assert recorder.state == "idle"
    assert [event for event, _ in events].count("wake") == 1
    assert ("empty", {"reason": "incomplete_request"}) in events


@pytest.mark.parametrize(
    "utterance",
    [
        "A falling body is called freefall. This explains gravity.",
        "When I say free fall that is a physics term.",
        "preceding conversation Freefall first",
        "A person can study this. Free fall is a physics term.",
    ],
)
def test_incidental_bare_name_is_not_a_wake(events, utterance):
    pytest.importorskip("numpy")
    recorder = voice.Listener(Spotter(), Transcriber([utterance, utterance]))
    recorder.begin("wake", speech(9000) * 15)
    recorder.finish()
    assert ("empty", {"reason": "wake_unconfirmed"}) in events
    assert not any(event == "command" for event, _ in events)


@pytest.mark.parametrize(
    "utterance",
    ["Freefall, open browser", "Okay, Freefall, open browser", "Earlier conversation. Hey Freefall, open browser"],
)
def test_deliberate_address_still_works(utterance):
    assert voice.command_after_wake(utterance) == "open browser"
