"""Verify local prewarming using a private, in-memory framed PCM stream."""

import asyncio
import importlib.util
from io import BytesIO
from pathlib import Path
import struct
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/transcribe.py"
spec = importlib.util.spec_from_file_location("voice_warm_worker", SCRIPT)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


@pytest.mark.parametrize(
    "profile, optional_installed, errors, expected",
    [
        (None, True, (), [0]),
        ({"recognizer": 0, "speed": 0.94}, True, (), [0]),
        ({"recognizer": 1, "speed": 1.06}, True, (), [1]),
        ({"recognizer": 1, "speed": 1.06}, False, (), [0]),
        ({"recognizer": 1, "speed": 1.06}, True, (1,), [1, 0]),
        (None, True, (0,), [0]),
    ],
)
def test_preload_selection_and_no_unsolicited_response(monkeypatch, profile, optional_installed, errors, expected):
    calls, replies = [], []

    class Model:
        def __init__(self, name, **kwargs):
            self.index = worker.RECOGNIZERS.index(name)

        async def warm(self):
            calls.append(self.index)
            if self.index in errors:
                raise RuntimeError("mock unavailable")

        async def transcribe(self, *args):
            pytest.fail("No PCM request was received")

    monkeypatch.setattr(worker, "LocalTranscription", Model)
    monkeypatch.setattr(worker, "load_profile", lambda: profile)
    monkeypatch.setattr(worker, "installed", lambda _: optional_installed)
    monkeypatch.setattr(worker, "respond", replies.append)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO()))
    asyncio.run(worker.run())
    assert calls == expected
    assert replies == []


def test_failed_calibrated_preload_and_later_profile_change(monkeypatch):
    profile = {"recognizer": 1, "speed": 1.0}
    calls = []

    class Model:
        def __init__(self, name, **kwargs):
            self.index = worker.RECOGNIZERS.index(name)

        async def warm(self):
            calls.append(("warm", self.index))
            raise RuntimeError("mock unavailable")

        async def transcribe(self, *args):
            calls.append(("transcribe", self.index))
            return "Hey Freefall, open Calculator"

    monkeypatch.setattr(worker, "LocalTranscription", Model)
    monkeypatch.setattr(worker, "load_profile", lambda: profile)
    monkeypatch.setattr(worker, "installed", lambda _: True)
    sample = bytes(32000)

    async def check():
        nonlocal profile
        model = worker.Recognizer()
        await model.warm()
        assert await model.transcribe(sample, wake_required=True) == "Hey Freefall, open Calculator"
        profile = {"recognizer": 1, "speed": 1.06}
        assert await model.transcribe(sample, wake_required=True) == "Hey Freefall, open Calculator"

    asyncio.run(check())
    assert calls == [("warm", 1), ("warm", 0), ("transcribe", 0), ("transcribe", 1)]


def test_warm_before_valid_frame_keeps_protocol(monkeypatch):
    pcm = bytes(3200)
    events = []

    class Model:
        async def warm(self):
            events.append("warm")

        async def transcribe(self, audio, **kwargs):
            assert audio == pcm
            assert kwargs == {"wake_required": True, "baseline_only": False}
            events.append("transcribe")
            return "Hey Freefall, open Calculator"

    frame = struct.pack("<I", len(pcm) | worker.WAKE_FRAME_FLAG) + pcm
    monkeypatch.setattr(worker, "Recognizer", Model)
    monkeypatch.setattr(worker, "prepare_microphone_audio", lambda audio: audio)
    monkeypatch.setattr(worker, "respond", events.append)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(frame)))
    asyncio.run(worker.run())
    assert events == ["warm", "transcribe", {"text": "Hey Freefall, open Calculator"}]


@pytest.mark.parametrize(
    "annotation",
    [
        "",
        "...♪…",
        "(water running)",
        "(gentle music)",
        "[silence] [silence].",
        "♪ (background noise)! ♪",
        "(water splashing)",
        "(music fades)",
        "[open calculator]",
        "(two plus three)",
    ],
)
def test_non_speech_annotations_return_empty(monkeypatch, annotation):
    pcm = bytes(3200)
    replies = []

    class Model:
        async def transcribe(self, *args, **kwargs):
            return annotation

    frames = b"".join(
        struct.pack("<I", len(pcm) | flag) + pcm for flag in (0, worker.WAKE_FRAME_FLAG, worker.BASELINE_FRAME_FLAG)
    )
    monkeypatch.setattr(worker, "Recognizer", Model)
    monkeypatch.setattr(worker, "prepare_microphone_audio", lambda audio: audio)
    monkeypatch.setattr(worker, "respond", replies.append)
    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=BytesIO(frames)))
    asyncio.run(worker.run())
    assert replies == [{"text": ""}] * 3


@pytest.mark.parametrize(
    "utterance",
    [
        "Type (gentle music) into the document",
        "Show me [silence]",
        "Type (two plus three)",
        "Play some music",
        "Water running",
        "♪ Sing happy birthday",
    ],
)
def test_spoken_requests_are_retained(utterance):
    assert worker.usable_transcript(utterance)
