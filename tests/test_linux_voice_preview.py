"""Verify speculative recognition never dispatches a partial or stale utterance."""

import importlib.util
from pathlib import Path
import struct
import threading

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
spec = importlib.util.spec_from_file_location("preview_listener", VOICE / "listener.py")
listener = importlib.util.module_from_spec(spec)
spec.loader.exec_module(listener)


class Spotter:
    def reset(self):
        pass

    def feed(self, _samples):
        return False


class Transcriber:
    text = "open calculator"

    def ask(self, pcm):
        return self.text


class Job:
    def __init__(self, pcm, ask):
        self.pcm = pcm
        self.text = ask(pcm)
        self.done = threading.Event()
        self.done.set()
        self.failed = False

    def result(self):
        return self.text


class Worker:
    def __init__(self):
        self.jobs = []

    def submit(self, pcm, ask):
        job = Job(pcm, ask)
        self.jobs.append(job)
        return job

    def discard(self):
        pass


@pytest.fixture
def setup(monkeypatch):
    pytest.importorskip("numpy")
    events = []
    monkeypatch.setattr(listener, "emit", lambda event, **fields: events.append((event, fields)))
    worker = Worker()
    transcriber = Transcriber()
    subject = listener.Listener(Spotter(), transcriber, worker=worker)

    def feed(amplitude, count):
        for _ in range(count):
            subject.feed(struct.pack("<h", amplitude) * listener.FRAME_SAMPLES)

    return subject, worker, transcriber, events, feed


def test_speculative_result_waits_until_endpoint(setup):
    subject, worker, _, events, feed = setup
    subject.begin("followup")
    feed(9000, 30)
    feed(0, listener.SPECULATIVE_QUIET_FRAMES + 1)
    assert len(worker.jobs) == 1
    assert ("partial", {"text": "open calculator"}) in events
    assert not any(event == "command" for event, _ in events)
    feed(0, listener.SILENCE_FRAMES - listener.SPECULATIVE_QUIET_FRAMES - 1)
    assert events[-1] == ("command", {"text": "open calculator"})
    assert len(worker.jobs) == 1


def test_resumed_speech_invalidates_candidate(setup):
    subject, worker, transcriber, events, feed = setup
    subject.begin("followup")
    feed(9000, 30)
    feed(0, listener.SILENCE_FRAMES - 1)
    assert len(worker.jobs) == 1
    transcriber.text = "open calculator and add two"
    feed(9000, 10)
    feed(0, listener.SILENCE_FRAMES)
    assert len(worker.jobs) == 2
    assert events[-1] == ("command", {"text": "open calculator and add two"})
    assert sum(event == "command" for event, _ in events) == 1


def test_wake_preview_never_includes_preceding_audio_or_private_dictation(setup):
    subject, _, transcriber, events, feed = setup
    subject.begin("wake")
    transcriber.text = "A private conversation. Hey Freefall, dictate a secret"
    feed(9000, 50)
    feed(0, listener.SILENCE_FRAMES)
    assert not any(event == "partial" for event, _ in events)
    assert events[-1] == ("command", {"text": "dictate a secret"})


def test_cancel_discards_speculative_session_result(setup):
    subject, _, _, events, feed = setup
    subject.token = 8
    subject.begin("session")
    feed(9000, 30)
    feed(0, listener.SPECULATIVE_QUIET_FRAMES + 2)
    subject.cancel()
    assert subject.candidate is None
    assert subject.state == "idle"
    assert not any(event == "command" for event, _ in events)


def test_quiet_conversation_accepts_changing_signal_after_floor_sample(setup, monkeypatch):
    subject, _, _, events, _ = setup
    clock = [100.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])

    def feed(amplitude, count):
        for _ in range(count):
            clock[0] += 0.02
            subject.feed(
                struct.pack("<h", amplitude) * listener.FRAME_SAMPLES,
                captured_at=clock[0],
            )

    subject.arm(9, 110.0, 100.0)
    feed(1, listener.SESSION_QUIET_FLOOR_FRAMES)
    for _ in range(listener.SESSION_ONSET_FRAMES // 2):
        feed(44, 1)
        feed(76, 1)
    assert subject.state == "session"
    assert subject.session_threshold < -49
    feed(60, 30)
    feed(1, listener.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 9, "text": "open calculator"})


def test_steady_quiet_noise_cannot_start_conversation(setup, monkeypatch):
    subject, worker, _, events, _ = setup
    clock = [100.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])

    def feed(amplitude, count):
        for _ in range(count):
            clock[0] += 0.02
            subject.feed(
                struct.pack("<h", amplitude) * listener.FRAME_SAMPLES,
                captured_at=clock[0],
            )

    subject.arm(9, 102.0, 100.0)
    feed(1, listener.SESSION_QUIET_FLOOR_FRAMES)
    feed(60, 60)
    assert subject.state == "armed"
    feed(1, 30)
    assert subject.state == "idle"
    assert events[-1][0] == "expired"
    assert not worker.jobs


def test_stationary_background_floor_prevents_low_snr_onset(setup, monkeypatch):
    subject, worker, _, events, _ = setup
    clock = [100.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])
    subject.arm(9, 102.0, 100.0)

    for amplitude in [45] * 40 + [52, 66] * 15 + [45] * 40:
        clock[0] += 0.02
        subject.feed(struct.pack("<h", amplitude) * listener.FRAME_SAMPLES, captured_at=clock[0])
    assert subject.state == "idle"
    assert events[-1][0] == "expired"
    assert not worker.jobs
