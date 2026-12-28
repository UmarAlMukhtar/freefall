"""Verify wake-aware calibrated decoding and framed transport without a microphone."""

import asyncio
import importlib.util
from io import BytesIO
from pathlib import Path
import struct
import sys
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/transcribe.py"
spec = importlib.util.spec_from_file_location("accent_wake_transcriber", SCRIPT)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)
listener = sys.modules["listener"]


@pytest.fixture
def learner(monkeypatch):
    calls = []
    answers = {"whisper:small": "Hey Freefall, open Spotify", "parakeet:v3": "Hey Freeful, open Spotify"}

    class Model:
        def __init__(self, name, **kwargs):
            self.name = name

        async def transcribe(self, pcm, rate):
            calls.append((self.name, pcm))
            return answers[self.name]

    monkeypatch.setattr(worker, "LocalTranscription", Model)
    monkeypatch.setattr(worker, "load_profile", lambda: {"recognizer": 1, "speed": 1.06})
    monkeypatch.setattr(worker, "installed", lambda _: True)
    return worker.Recognizer(), calls, answers


def test_missing_wake_falls_back_on_original_pcm_and_keeps_calibrated_commands(learner):
    recognizer, calls, _ = learner
    pcm = bytes(32000)
    result = asyncio.run(recognizer.transcribe(pcm, wake_required=True))
    assert result == "Hey Freefall, open Spotify"
    assert calls == [("parakeet:v3", worker.adjust_pcm(pcm, 1.06)), ("whisper:small", pcm)]
    result = asyncio.run(recognizer.transcribe(pcm))
    assert result == "Hey Freeful, open Spotify"
    assert [name for name, _ in calls] == ["parakeet:v3", "whisper:small", "parakeet:v3"]


def test_valid_isolated_wake_keeps_calibrated_decoding(learner):
    recognizer, calls, answers = learner
    answers["parakeet:v3"] = "Hey Freefall"
    result = asyncio.run(recognizer.transcribe(bytes(32000), wake_required=True))
    assert result == "Hey Freefall"
    assert len(calls) == 1


def test_garbled_followup_falls_back_and_baseline_retry_does_not_reapply_profile(learner):
    recognizer, calls, answers = learner
    answers["parakeet:v3"] = "freefall freefall freefall freefall freefall"
    answers["whisper:small"] = "Open Firefox"
    pcm = bytes(32000)
    assert asyncio.run(recognizer.transcribe(pcm)) == "Open Firefox"
    assert calls[-1] == ("whisper:small", pcm)
    calls.clear()
    assert asyncio.run(recognizer.transcribe(pcm, baseline_only=True)) == "Open Firefox"
    assert calls == [("whisper:small", pcm)]


def test_framed_worker_honors_flags_and_preserves_ordinary_frames(monkeypatch):
    pcm = bytes(3200)
    frames = b"".join(
        struct.pack("<I", len(pcm) | flags) + pcm for flags in (0, worker.WAKE_FRAME_FLAG, worker.BASELINE_FRAME_FLAG)
    )
    calls, replies = [], []

    class Recognizer:
        async def transcribe(self, audio, **kwargs):
            calls.append((audio, kwargs))
            return "Hello"

    monkeypatch.setattr(worker, "Recognizer", Recognizer)
    monkeypatch.setattr(worker, "prepare_microphone_audio", lambda audio: audio)
    monkeypatch.setattr(worker, "respond", replies.append)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(frames)))
    asyncio.run(worker.run())
    assert calls == [
        (pcm, {"wake_required": False, "baseline_only": False}),
        (pcm, {"wake_required": True, "baseline_only": False}),
        (pcm, {"wake_required": False, "baseline_only": True}),
    ]
    assert replies == [{"text": "Hello"}] * 3


@pytest.mark.parametrize(
    "header",
    [
        worker.WAKE_FRAME_FLAG | 2,
        worker.BASELINE_FRAME_FLAG | 3201,
        worker.WAKE_FRAME_FLAG | (worker.MAX_PCM + 2),
        worker.WAKE_FRAME_FLAG | worker.BASELINE_FRAME_FLAG | 3200,
        1 << 29 | 3200,
    ],
)
def test_invalid_flagged_lengths_do_not_reach_decoder(monkeypatch, header):
    class Recognizer:
        async def transcribe(self, *args, **kwargs):
            pytest.fail("Invalid frame reached decoder")

    monkeypatch.setattr(worker, "Recognizer", Recognizer)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(struct.pack("<I", header))))
    asyncio.run(worker.run())


def test_listener_routes_initial_wake_and_cropped_retry_separately(monkeypatch):
    calls, events = [], []

    class Transcriber:
        def ask(self, pcm):
            calls.append(("ordinary", pcm))
            return "Open Firefox"

        def ask_wake(self, pcm):
            calls.append(("wake", pcm))
            return "Hey Freeful"

        def ask_retry(self, pcm):
            calls.append(("baseline retry", pcm))
            return "Hey Freefall, Open Firefox"

    local = listener.Listener(SimpleNamespace(reset=lambda: None), Transcriber())
    local.report = lambda event, **fields: events.append((event, fields))
    local.state = "wake"
    local.audio.extend(b"initial audio")
    monkeypatch.setattr(local, "retry_clip", lambda pcm: b"cropped retry")
    local.finish()
    assert calls == [("wake", b"initial audio"), ("baseline retry", b"cropped retry")]
    assert ("command", {"text": "Open Firefox"}) in events

    calls.clear()
    local.state = "followup"
    local.audio.extend(b"followup audio")
    local.finish()
    assert calls == [("ordinary", b"followup audio")]


def test_transcriber_frame_methods_use_distinct_bits(monkeypatch):
    t = listener.Transcriber(Path("/unused/python"))
    calls = []
    monkeypatch.setattr(t, "_ask", lambda pcm, flags: calls.append((pcm, flags)))
    t.ask(b"first")
    t.ask_wake(b"second")
    t.ask_retry(b"third")
    assert calls == [
        (b"first", 0),
        (b"second", worker.WAKE_FRAME_FLAG),
        (b"third", worker.BASELINE_FRAME_FLAG),
    ]
