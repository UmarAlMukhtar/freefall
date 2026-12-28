"""Check persistent voice framing with a clock and deterministic recognition."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import struct

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
SPEC = spec_from_file_location("continuous_voice_listener", SOURCE)
voice = module_from_spec(SPEC)
SPEC.loader.exec_module(voice)


class Spotter:
    def reset(self):
        pass


class Transcriber:
    text = "open calculator"
    retry = ""

    def start(self):
        pass

    def ask(self, _pcm):
        return self.text

    def ask_retry(self, _pcm):
        return self.retry


@pytest.fixture
def listener(monkeypatch):
    pytest.importorskip("numpy")
    events = []
    monkeypatch.setattr(voice, "emit", lambda event, **fields: events.append((event, fields)))
    clock = [100.0]
    monkeypatch.setattr(voice.time, "monotonic", lambda: clock[0])
    wake = voice.Listener(Spotter(), Transcriber(), continuous=True)

    def feed(amplitude, count=1):
        pcm = struct.pack("<h", amplitude) * voice.FRAME_SAMPLES
        for _ in range(count):
            clock[0] += 0.02
            wake.feed(pcm, captured_at=clock[0])

    return wake, events, clock, feed


def test_open_followup_waits_past_timed_window_and_ignores_stale_input(listener):
    wake, events, clock, feed = listener
    wake.arm(12, None, clock[0])
    assert events == [("armed", {"token": 12, "continuous": True})]
    for _ in range(voice.SESSION_ONSET_FRAMES):
        wake.feed(struct.pack("<h", 12000) * voice.FRAME_SAMPLES, captured_at=clock[0] - 0.1)
    feed(12, 900)
    assert wake.state == "armed"
    assert len(wake.onset) <= voice.SESSION_ROLL_FRAMES
    assert not wake.audio
    assert not any(name in {"wake", "expired"} for name, _ in events)
    feed(12000, voice.SESSION_ONSET_FRAMES + 10)
    feed(12, voice.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 12, "text": "open calculator"})


def test_open_followup_can_be_cancelled(listener):
    wake, events, clock, _ = listener
    wake.arm(8, None, clock[0])
    wake.cancel()
    assert wake.state == "idle"
    assert wake.token is None
    assert any(name == "armed" for name, _ in events)


def test_open_followup_requires_preference(listener):
    wake, events, clock, _ = listener
    wake.continuous = False
    wake.arm(3, None, clock[0])
    assert wake.state == "idle"
    assert events == [("expired", {"token": 3})]


def test_repeated_wake_keeps_same_open_token(listener):
    wake, events, clock, feed = listener
    wake.arm(5, None, clock[0])
    wake.transcriber.text = "Hey Freefall."
    feed(10000, voice.SESSION_ONSET_FRAMES + 10)
    feed(12, voice.SILENCE_FRAMES)
    assert events[-1] == ("armed", {"token": 5, "continuous": True})
    assert wake.state == "armed"


def test_initial_wake_hands_off_only_fresh_audio_after_the_name(listener):
    wake, events, clock, feed = listener
    wake.transcriber.text = "Hey Freefall."
    wake.last_capture = clock[0] - 0.02
    wake.begin("wake", b"wake word pcm")
    wake.finish()
    assert events[-1] == ("empty", {"reason": "wake_only"})
    feed(8000, voice.SESSION_ONSET_FRAMES)
    assert wake.state == "idle"
    wake.arm(29, None, clock[0])
    assert wake.state == "session"
    assert wake.handoff_audio == []
    assert wake.audio == struct.pack("<h", 8000) * voice.FRAME_SAMPLES * voice.SESSION_ONSET_FRAMES
    wake.transcriber.text = "what time is it"
    feed(12, voice.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 29, "text": "what time is it"})


def test_full_wake_handoff_drops_prefix_and_suffix_together(listener, monkeypatch):
    wake, events, clock, feed = listener
    monkeypatch.setattr(voice, "WAKE_HANDOFF_FRAMES", 5)
    wake.transcriber.text = "Hey Freefall."
    wake.last_capture = clock[0] - 0.02
    wake.begin("wake", b"wake word pcm")
    wake.finish()
    feed(8000, 6)
    wake.arm(29, None, clock[0])
    feed(8000, voice.SESSION_ONSET_FRAMES)
    assert wake.state == "armed"
    assert not wake.audio
    assert not any(name == "command" for name, _ in events)


def test_request_longer_than_old_limit_is_transcribed_in_full(listener, monkeypatch):
    wake, events, clock, feed = listener
    frames_seen = []
    monkeypatch.setattr(
        wake.transcriber, "ask", lambda pcm: frames_seen.append(len(pcm) // voice.FRAME_BYTES) or "rest"
    )
    wake.arm(4, None, clock[0])
    feed(8000, 1200)
    assert wake.state == "session"
    assert not frames_seen
    feed(12, voice.SILENCE_FRAMES)
    assert events[-1] == ("command", {"token": 4, "text": "rest"})
    assert frames_seen == [1200 + voice.SILENCE_FRAMES]


def test_overrun_drops_clip_and_waits_for_quiet_before_another_open_turn(listener, monkeypatch):
    wake, events, clock, feed = listener
    monkeypatch.setattr(voice, "MAX_FRAMES", 25)
    wake.arm(4, None, clock[0])
    feed(8000, 25)
    assert events[-1] == ("empty", {"token": 4, "reason": "too_long"})
    wake.cancel()
    wake.arm(5, None, clock[0])
    feed(8000, 60)
    assert wake.state == "armed"
    assert not any(name == "command" for name, _ in events)
    feed(12, voice.SESSION_ONSET_FRAMES)
    feed(8000, voice.SESSION_ONSET_FRAMES)
    assert wake.state == "session"


@pytest.mark.parametrize(
    ("initial", "retry", "reason"),
    [
        ("Hey Freefall.", "", "wake_only"),
        ("Hit Free Fall", "K free fall", "wake_only"),
        ("Hi, Freefall", "Oh Free Fall", "wake_only"),
        ("Get freefall.", "K3 fall", "wake_only"),
        ("Hit Free Fall", "Open the browser", "wake_only"),
        ("Hit Free Fall", "Hey Freefall, open the browser", "wake_only"),
        ("Put Freefall", "Hey Freefall, open the browser", "wake_unconfirmed"),
        ("Get Freefall, open the browser", "K3 fall", "wake_unconfirmed"),
        ("Here freefall, open my browser.", "Hey Freefall, open the browser", "wake_unconfirmed"),
        ("Here freefall, open my browser.", "Here freefall, open my browser", "wake_unconfirmed"),
        ("Every fall, what time is it?", "Well there, Hey Freefall, what time is it?", "wake_unconfirmed"),
        (
            "Here freefall, please don't open my browser.",
            "Hey Freefall, please don't open my browser.",
            "wake_unconfirmed",
        ),
        ('Every fall, "open my browser."', "Hey Freefall, open my browser.", "wake_unconfirmed"),
        ("Here freefall, open my", "Hey Freefall, open my", "wake_unconfirmed"),
        ("Hit Free Fall, open the browser", "K free fall, open the browser", "wake_unconfirmed"),
        ("When I say Hey Freefall, that is how it wakes", "", "wake_unconfirmed"),
        ("When I say Hey Freefall, that is how it wakes", "Hey Freefall, open browser", "wake_unconfirmed"),
        ('I heard "Hey Freefall, open my browser"', "", "wake_unconfirmed"),
        ("Hey free foal, open my browser", "Hey freefold", "wake_unconfirmed"),
    ],
)
def test_wake_only_confirmation_preserves_command_boundary(listener, initial, retry, reason):
    wake, events, _, _ = listener
    wake.transcriber.text = initial
    wake.transcriber.retry = retry
    wake.retry_clip = lambda pcm: pcm
    wake.begin("wake", b"synthetic clip")
    wake.finish()
    assert events[-1] == ("empty", {"reason": reason})
    assert wake.state == "idle"
    assert not any(name == "command" for name, _ in events)


def test_misheard_wake_only_does_not_authorize_a_long_utterance(listener):
    wake, events, _, _ = listener
    wake.transcriber.text = "Get freefall."
    wake.begin("wake", bytes((voice.WAKE_ONLY_CLIP_FRAMES + 1) * voice.FRAME_BYTES))
    wake.finish()
    assert events[-1] == ("empty", {"reason": "wake_unconfirmed"})


@pytest.mark.parametrize(
    ("initial", "retry", "expected"),
    [
        ("Here freefall, open my browser.", "Hey Freefall, open my browser.", "open my browser"),
        ("Every fall, what time is it?", "Hey, Freefall, what time is it?", "what time is it"),
    ],
)
def test_compound_wake_requires_both_transcripts_to_agree_on_complete_request(listener, initial, retry, expected):
    wake, events, _, _ = listener
    wake.transcriber.text = initial
    wake.transcriber.retry = retry
    wake.retry_clip = lambda pcm: pcm
    wake.begin("wake", b"synthetic clip")
    wake.finish()
    assert events[-1] == ("command", {"text": expected})
