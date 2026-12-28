"""Capture recovery and endpoint boundaries for the Linux voice listener."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import queue
import struct
import threading

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
_spec = spec_from_file_location("freefall_voice_capture", SOURCE)
voice = module_from_spec(_spec)
_spec.loader.exec_module(voice)


class Spotter:
    wake = False

    def feed(self, _samples):
        return self.wake

    def reset(self):
        self.wake = False


class Transcriber:
    def __init__(self, text):
        self.text = text
        self.clips = []

    def start(self):
        pass

    def ask(self, pcm):
        self.clips.append(pcm)
        return self.text


def pcm(amplitude):
    return struct.pack("<h", amplitude) * voice.FRAME_SAMPLES


@pytest.fixture
def events(monkeypatch):
    emitted = []
    monkeypatch.setattr(voice, "emit", lambda event, **fields: emitted.append((event, fields)))
    return emitted


def make_reader():
    # No hardware or reader thread: emulate only the timestamped PCM queue.
    reader = voice.MicrophoneReader.__new__(voice.MicrophoneReader)
    reader.frames = queue.Queue(maxsize=voice.QUEUE_FRAMES)
    reader.failed = threading.Event()
    reader.stopped = threading.Event()
    return reader


def test_recent_post_endpoint_audio_is_preserved(monkeypatch):
    reader = make_reader()
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    reader.frames.put((96.0, pcm(500)))
    reader.frames.put((100.0, pcm(800)))

    assert reader.discard_stale_backlog() is False
    assert reader.next_frame() == pcm(500)
    assert reader.next_frame() == pcm(800)


def test_missing_prefix_discards_whole_backlog(monkeypatch):
    reader = make_reader()
    monkeypatch.setattr(voice.time, "monotonic", lambda: 100.0)
    reader.frames.put((90.0, pcm(500)))
    reader.frames.put((100.0, pcm(800)))

    assert reader.discard_stale_backlog() is True
    assert reader.frames.empty()
    reader.frames.put((100.0, pcm(1000)))
    assert reader.next_frame() == pcm(1000)


def test_recording_failure_emits_distinct_event(events):
    reader = make_reader()
    reader.fail("The microphone disconnected. Reconnect it or resume listening.")

    assert events == [
        ("recording_error", {"message": "The microphone disconnected. Reconnect it or resume listening."})
    ]
    with pytest.raises(voice.CaptureError):
        reader.check()


def test_one_shot_wake_keeps_the_command_onset_and_ends_in_stationary_noise(events):
    pytest.importorskip("numpy")
    spotter = Spotter()
    transcriber = Transcriber("Hey Freefall open YouTube and play latest Linus video")
    listener = voice.Listener(spotter, transcriber)
    noise = pcm(2300)
    for _ in range(voice.PRE_ROLL_FRAMES):
        listener.feed(noise)
    wake_onset = pcm(9000)
    listener.feed(wake_onset)
    spotter.wake = True
    listener.feed(pcm(10000))
    for _ in range(20):
        listener.feed(pcm(12000))
    # A brief phrase pause must not complete the request.
    for _ in range(voice.SILENCE_FRAMES - 1):
        listener.feed(noise)
    assert not transcriber.clips
    listener.feed(pcm(11000))
    for _ in range(voice.SILENCE_FRAMES):
        listener.feed(noise)

    assert len(transcriber.clips) == 1
    assert wake_onset in transcriber.clips[0]
    assert ("command", {"text": "open YouTube and play latest Linus video"}) in events


def test_duration_cap_rejects_unfinished_commands(events, monkeypatch):
    pytest.importorskip("numpy")
    monkeypatch.setattr(voice, "MAX_FRAMES", 10)
    transcriber = Transcriber("Hey Freefall open")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake")
    for _ in range(voice.MAX_FRAMES):
        listener.feed(pcm(8000))

    assert listener.state == "idle"
    assert not transcriber.clips
    assert ("empty", {"reason": "too_long"}) in events


def test_heartbeat_requires_complete_microphone_frames(events, monkeypatch):
    class Ready:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def register(self, *_args):
            pass

        def select(self, _timeout):
            return True

    class Stream:
        def __init__(self):
            self.chunks = iter([pcm(1000)[:10], pcm(1000)[10:], pcm(500), b""])

        def read(self, _size):
            return next(self.chunks)

    reader = make_reader()
    reader.stream = Stream()
    times = iter([0.0, 1.0, voice.HEARTBEAT_INTERVAL + 1.0])
    monkeypatch.setattr(voice.selectors, "DefaultSelector", Ready)
    monkeypatch.setattr(voice.time, "monotonic", lambda: next(times))

    reader.read()

    assert reader.frames.qsize() == 2
    assert events[0] == ("heartbeat", {})
    assert events[1][0] == "recording_error"
