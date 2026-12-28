"""Bounded local retry and independent wake/command attempts."""

from test_freefall_capture_health import events as events
from test_freefall_capture_health import pcm, Spotter, voice

import pytest


class ScriptedTranscriber:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.clips = []

    def start(self):
        pass

    def ask(self, clip):
        self.clips.append(clip)
        return next(self.responses)


def feed_speech(listener, amplitude=10000):
    for _ in range(10):
        listener.feed(pcm(amplitude))
    for _ in range(voice.SILENCE_FRAMES):
        listener.feed(voice.ZERO_FRAME)


def test_retry_recovers_then_repeated_command_dispatches_once(events):
    transcriber = ScriptedTranscriber("", "preceding conversation. Hey Freefall first", "Freefall second")
    checks = []
    listener = voice.Listener(Spotter(), transcriber, lambda: checks.append(True))
    onset = pcm(8000) * 10
    listener.begin("wake", voice.ZERO_FRAME * 60 + onset)
    feed_speech(listener)
    assert len(transcriber.clips) == 2
    assert (
        transcriber.clips[0]
        == voice.ZERO_FRAME * 60 + onset + pcm(10000) * 10 + voice.ZERO_FRAME * voice.SILENCE_FRAMES
    )
    assert onset in transcriber.clips[1]
    assert len(transcriber.clips[1]) < len(transcriber.clips[0])
    assert len(transcriber.clips[1]) < 24 * voice.RATE * 2
    assert listener.state == "idle"
    assert listener.audio == b""
    listener.begin("wake", pcm(20000) * 10)
    feed_speech(listener, 15000)
    assert onset not in transcriber.clips[2]
    assert len(checks) == 3
    assert [fields["text"] for event, fields in events if event == "command"] == ["first", "second"]


def test_wake_retry_requires_explicit_name_and_recovers_next_attempt(events):
    transcriber = ScriptedTranscriber("open browser", "ambient conversation", "Freefall open browser")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake")
    feed_speech(listener)
    assert ("empty", {"reason": "wake_unconfirmed"}) in events
    assert not any(event == "command" for event, _ in events)
    listener.begin("wake")
    feed_speech(listener)
    assert [fields["text"] for event, fields in events if event == "command"] == ["open browser"]


@pytest.mark.parametrize(
    "spoken, eof, backend, profile_enabled, expected",
    [
        ("Hey Freefall, okay, can you just open up my…", False, "local", False, "incomplete_app_launch"),
        ("Hey Freefall open the", False, "local", True, "incomplete_request"),
        ("Hey Freefall open the", True, "local", False, "incomplete_request"),
        ("Hey Freefall open the", False, "hosted", False, "incomplete_request"),
        ("Hey Freefall click the", False, "local", False, "incomplete_request"),
        ("Hey Freefall type", False, "local", False, "incomplete_request"),
        ("Hey Freefall search for", False, "local", False, "incomplete_request"),
        ("Hey Freefall open Firefox and", False, "local", False, "incomplete_request"),
        ("open up my", False, "local", False, "wake_unconfirmed"),
    ],
)
def test_only_confirmed_local_dangling_app_request_can_emit_fixed_clarification(
    events, monkeypatch, spoken, eof, backend, profile_enabled, expected
):
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", backend)
    profile = type("Profile", (), {"enabled": lambda self: profile_enabled})()
    listener = voice.Listener(Spotter(), ScriptedTranscriber(spoken, spoken), profile=profile)
    listener.begin("wake", pcm(10000) * 10)
    listener.voiced = 10
    listener.quiet = voice.INCOMPLETE_SILENCE_FRAMES
    listener.finish(eof=eof)
    assert events[-1] == ("empty", {"reason": expected})
    assert listener.state == "idle"
    assert not any(event in {"command", "partial"} for event, _ in events)


def test_wake_pause_then_command_stays_in_same_clip(events):
    transcriber = ScriptedTranscriber("Freefall open settings")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake", pcm(10000) * 10)
    for _ in range(voice.SILENCE_FRAMES + 10):
        listener.feed(voice.ZERO_FRAME)
    assert not transcriber.clips
    feed_speech(listener)
    assert len(transcriber.clips) == 1
    assert ("command", {"text": "open settings"}) in events


def test_confirmed_followup_retries_blank_then_waits_independently(events):
    transcriber = ScriptedTranscriber("Freefall", "", "open settings", "Freefall")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake", pcm(10000) * 10)
    for _ in range(voice.WAKE_SILENCE_FRAMES):
        listener.feed(voice.ZERO_FRAME)
    assert listener.state == "followup"
    feed_speech(listener)
    assert ("command", {"text": "open settings"}) in events
    listener.begin("wake", pcm(10000) * 10)
    for _ in range(voice.WAKE_SILENCE_FRAMES + voice.WAKE_WAIT_FRAMES):
        listener.feed(voice.ZERO_FRAME)
    assert ("empty", {"reason": "no_request"}) in events


@pytest.mark.parametrize("amplitude,frames", [(0, 10), (10000, 2)])
def test_retry_skips_silence_and_short_clips(events, amplitude, frames):
    transcriber = ScriptedTranscriber("")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake", pcm(amplitude) * frames)
    listener.finish()
    assert len(transcriber.clips) == 1
    assert ("empty", {"reason": "unintelligible"}) in events


def test_slow_inference_skips_retry(events, monkeypatch):
    times = iter([0.0, voice.RETRY_MAX_FIRST_PASS + 1.0])
    monkeypatch.setattr(voice.time, "monotonic", lambda: next(times))
    transcriber = ScriptedTranscriber("")
    listener = voice.Listener(Spotter(), transcriber)
    listener.begin("wake")
    feed_speech(listener)
    assert len(transcriber.clips) == 1


def test_capture_failure_in_retry_cannot_dispatch(events):
    transcriber = ScriptedTranscriber("", "Freefall open browser")

    def check_audio():
        if len(transcriber.clips) == 2:
            raise voice.CaptureError("overflow")

    listener = voice.Listener(Spotter(), transcriber, check_audio)
    listener.begin("wake")
    with pytest.raises(voice.CaptureError):
        feed_speech(listener)
    assert not any(event == "command" for event, _ in events)


@pytest.mark.parametrize("speech_frames,padding_frames", [(20, 8), (160, 2)])
def test_retry_leading_padding_depends_on_cropped_duration(speech_frames, padding_frames):
    listener = voice.Listener(Spotter(), ScriptedTranscriber())
    clip = pcm(10000) * speech_frames
    retry = listener.retry_clip(clip)
    assert retry is not None
    # Allow one interpolated sample at the transition into voiced audio.
    leading_samples = padding_frames * voice.FRAME_SAMPLES / voice.RETRY_SPEED
    assert retry[: 2 * int(leading_samples - 1)] == bytes(2 * int(leading_samples - 1))
    assert retry[2 * int(leading_samples + 1) : 2 * int(leading_samples + 2)] != b"\x00\x00"
