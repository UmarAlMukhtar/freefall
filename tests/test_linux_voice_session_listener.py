"""Deterministic follow-up framing and control, without a microphone or ASR."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import os
import struct

import pytest

SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
_spec = spec_from_file_location("session_listener", SOURCE)
voice = module_from_spec(_spec)
_spec.loader.exec_module(voice)


class Spotter:
    wake = False

    def feed(self, _samples):
        return self.wake

    def reset(self):
        self.wake = False


class Transcriber:
    def __init__(self):
        self.text = "open calculator"
        self.clips = []

    def start(self):
        pass

    def ask(self, pcm):
        self.clips.append(pcm)
        return self.text


def pcm(amplitude):
    return struct.pack("<h", amplitude) * voice.FRAME_SAMPLES


@pytest.fixture
def session(monkeypatch):
    pytest.importorskip("numpy")
    events = []
    monkeypatch.setattr(voice, "emit", lambda event, **fields: events.append((event, fields)))
    listener = voice.Listener(Spotter(), Transcriber())
    clock = [100.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])

    def feed(amplitude, count=1):
        for _ in range(count):
            clock[0] += 0.02
            listener.feed(pcm(amplitude), captured_at=clock[0])

    return listener, events, clock, feed


def test_session_uses_fresh_onset_and_preserves_noise_estimate(session):
    listener, events, clock, feed = session
    feed(1000, voice.PRE_ROLL_FRAMES)
    noise = listener.noise_db
    now = clock[0]
    listener.arm(12, now + 10, now)
    assert listener.noise_db == noise
    assert events == [("armed", {"token": 12, "deadline": now + 10})]
    for _ in range(voice.SESSION_ONSET_FRAMES):
        listener.feed(pcm(14000), captured_at=now - 0.1)
    feed(1000, 45)
    feed(12000, voice.SESSION_ONSET_FRAMES - 1)
    feed(1000)
    assert listener.state == "armed"
    feed(9000, voice.SESSION_ONSET_FRAMES)
    assert listener.state == "session"
    feed(8500, 10)
    feed(1000, voice.SILENCE_FRAMES)
    assert listener.state == "idle"
    assert len(listener.transcriber.clips) == 1
    assert pcm(14000) not in listener.transcriber.clips[0]
    assert pcm(9000) in listener.transcriber.clips[0]
    assert ("command", {"token": 12, "text": "open calculator"}) in events
    assert all(fields.get("token") == 12 for _, fields in events)


def test_silence_expires_without_transcription(session):
    listener, events, clock, feed = session
    listener.arm(42, clock[0] + 1, clock[0])
    feed(50, 60)
    assert listener.state == "idle"
    assert events[-1] == ("expired", {"token": 42})
    assert not listener.transcriber.clips


def test_deadline_applies_to_speech_onset_not_endpoint(session):
    listener, events, clock, feed = session
    listener.arm(7, clock[0] + 0.15, clock[0])
    feed(8000, voice.SESSION_ONSET_FRAMES + 25)
    assert listener.state == "session"
    feed(50, voice.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 7, "text": "open calculator"})


def test_wake_only_waits_again_and_strips_repeated_leading_names(session):
    listener, events, clock, feed = session
    listener.arm(9, clock[0] + 2, clock[0])
    listener.transcriber.text = "Hey Freefall, Free fall."
    feed(8000, voice.SESSION_ONSET_FRAMES)
    feed(50, voice.SILENCE_FRAMES)
    assert listener.state == "armed"
    assert events[-1] == ("armed", {"token": 9, "deadline": clock[0] + 6})
    listener.transcriber.text = "Freefall, hey Freefall, tell me about Freefall"
    feed(9000, voice.SESSION_ONSET_FRAMES)
    feed(50, voice.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 9, "text": "tell me about Freefall"})


def test_arm_during_normal_wake_and_cancel_leave_it_intact(session):
    listener, events, clock, feed = session
    listener.transcriber.text = "ordinary speech without activation"
    listener.spotter.wake = True
    feed(8000)
    assert listener.state == "wake"
    listener.arm(23, clock[0] + 10, clock[0])
    listener.cancel()
    assert listener.state == "wake"
    feed(9000, 10)
    feed(50, voice.SILENCE_FRAMES)
    assert ("expired", {"token": 23}) in events
    assert events[-1] == ("empty", {"reason": "wake_unconfirmed"})


def test_cancellation_discards_pending_session_command(session):
    listener, events, clock, feed = session
    listener.arm(3, clock[0] + 4, clock[0])
    feed(8000, voice.SESSION_ONSET_FRAMES)
    listener.poll_control = listener.cancel
    feed(50, voice.SILENCE_FRAMES)
    assert listener.state == "idle"
    assert not any(event == "command" for event, _ in events)


def test_control_split_invalid_deadline_and_cancel(session):
    listener, events, clock, _ = session
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd, "rb") as stream, os.fdopen(write_fd, "wb", buffering=0) as writer:
        control = voice.ControlInput(stream, listener)
        control.poll()  # Empty pipe does not block.
        writer.write(b"arm 4 110")
        control.poll()
        assert listener.state == "idle"
        writer.write(b"\n")
        control.poll()
        assert listener.token == 4
        writer.write(b"cancel\narm 5 99\narm 6 116\n")
        control.poll()
        assert listener.state == "idle"
        assert events[-2:] == [("expired", {"token": 5}), ("expired", {"token": 6})]


def test_session_duration_cap_reports_tagged_empty(session, monkeypatch):
    listener, events, clock, feed = session
    monkeypatch.setattr(voice, "MAX_FRAMES", voice.SESSION_ONSET_FRAMES + 2)
    listener.arm(11, clock[0] + 4, clock[0])
    feed(8000, voice.MAX_FRAMES)
    assert listener.state == "idle"
    assert events[-1] == ("empty", {"token": 11, "reason": "too_long"})
    assert not listener.transcriber.clips


def test_session_asr_failure_reports_tagged_error(session):
    listener, events, clock, feed = session

    def fail(_):
        raise RuntimeError("Recognition unavailable")

    listener.transcriber.ask = fail
    listener.arm(13, clock[0] + 4, clock[0])
    feed(8000, voice.SESSION_ONSET_FRAMES)
    feed(50, voice.SILENCE_FRAMES)
    assert listener.state == "idle"
    assert events[-1] == ("error", {"token": 13, "message": "Recognition unavailable"})


def test_kws_only_gain_is_bounded_and_preserves_raw_wake_clip(session):
    listener, events, _, feed = session
    np = pytest.importorskip("numpy")
    samples_seen = []

    def detect(samples):
        samples_seen.append(samples.copy())
        return listener.spotter.wake

    listener.spotter.feed = detect
    feed(0, voice.KWS_MIN_FLOOR_FRAMES)
    assert np.all(samples_seen[-1] == 0)
    feed(20)
    assert np.max(samples_seen[-1]) == pytest.approx(20 * 8 / 32768)
    feed(2000)
    assert np.max(samples_seen[-1]) == pytest.approx(0.15)
    feed(9000)
    assert np.max(samples_seen[-1]) == pytest.approx(9000 / 32768)
    listener.transcriber.text = "Hey Freefall open calculator"
    listener.spotter.wake = True
    feed(100)
    seen_count = len(samples_seen)
    feed(9000, 10)
    feed(0, voice.SILENCE_FRAMES)
    assert len(samples_seen) == seen_count
    assert pcm(100) in listener.transcriber.clips[0]
    assert pcm(800) not in listener.transcriber.clips[0]
    assert ("command", {"text": "open calculator"}) in events


def test_kws_gain_does_not_amplify_stationary_loud_noise(session):
    listener, _, _, feed = session
    np = pytest.importorskip("numpy")
    samples_seen = []
    listener.spotter.feed = lambda samples: samples_seen.append(samples.copy()) or False
    feed(1000, voice.PRE_ROLL_FRAMES)
    feed(100)
    assert np.max(samples_seen[-1]) == pytest.approx(100 / 32768)


def test_session_retains_quiet_early_phoneme_before_confirmed_onset(session):
    listener, events, clock, feed = session
    listener.arm(22, clock[0] + 4, clock[0])
    feed(0, 45)
    feed(50, 8)
    feed(0, 11)
    feed(8000, voice.SESSION_ONSET_FRAMES)
    assert listener.state == "session"
    feed(0, voice.SILENCE_FRAMES)
    assert pcm(50) in listener.transcriber.clips[0]
    assert ("command", {"token": 22, "text": "open calculator"}) in events


def test_armed_levels_report_live_microphone_before_speech_onset(session):
    listener, events, clock, feed = session
    now = clock[0]
    listener.arm(41, now + 15, now)
    listener.feed(pcm(30000), captured_at=now - 0.02)
    feed(0, voice.LEVEL_EVERY_FRAMES - 1)
    assert len(events) == 1
    feed(0)
    feed(100, voice.LEVEL_EVERY_FRAMES)
    assert listener.state == "armed"
    assert events[1] == ("level", {"token": 41, "value": 0.0})
    assert events[2][0] == "level"
    assert events[2][1]["token"] == 41
    assert 0 < events[2][1]["value"] < 1
    assert not listener.transcriber.clips
