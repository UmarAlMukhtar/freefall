"""Verify that long local commands keep their complete audio and transcript."""

import asyncio
import importlib.util
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/transcribe.py"
spec = importlib.util.spec_from_file_location("long_pcm_transcriber", SCRIPT)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


def pcm(seconds, sample=b"\x00\x04"):
    return sample * (worker.RATE * seconds)


def test_long_speech_chunks_at_quiet_boundary_and_preserves_every_sample():
    raw = pcm(17) + pcm(1, b"\0\0") + pcm(45)
    segments = list(worker.speech_segments(raw))
    assert 17 < len(segments[0]) / (worker.RATE * 2) < 18
    assert b"".join(segments) == raw
    assert all(0 < len(chunk) <= worker.SINGLE_CLIP_SAMPLES * 2 for chunk in segments)


@pytest.mark.parametrize("seconds", [24, 32, 64, 93, 100])
def test_chunks_keep_tail_and_leave_room_for_calibration(seconds):
    raw = pcm(seconds)
    segments = list(worker.speech_segments(raw))
    assert b"".join(segments) == raw
    assert all(worker.RATE * 2 <= len(chunk) <= worker.SINGLE_CLIP_SAMPLES * 2 for chunk in segments)


def test_near_limit_clip_does_not_put_trailing_silence_in_a_separate_segment():
    final_phrase = pcm(2, b"\x00\x08")
    raw = pcm(20) + final_phrase + pcm(2, b"\0\0")
    segments = list(worker.speech_segments(raw))
    assert len(segments) == 2
    assert segments[-1].endswith(final_phrase + pcm(2, b"\0\0"))
    assert len(segments[-1]) >= worker.MIN_FINAL_SAMPLES * 2
    assert b"".join(segments) == raw


@pytest.mark.parametrize("wake_required,baseline_only", [(True, False), (False, True), (False, False)])
def test_long_command_combines_each_segment_and_preserves_flags(wake_required, baseline_only):
    calls = []

    class Model:
        async def transcribe(self, audio, **flags):
            calls.append((audio, flags))
            return {1: "Hey Freefall, start here.", 2: "This part follows.", 3: "This is the final word."}[len(calls)]

    raw = pcm(61)
    result = asyncio.run(
        worker.transcribe_request(Model(), raw, wake_required=wake_required, baseline_only=baseline_only)
    )
    assert result == "Hey Freefall, start here. This part follows. This is the final word."
    assert b"".join(audio for audio, _ in calls) == raw
    assert [flags for _, flags in calls] == [
        {"wake_required": wake_required, "baseline_only": baseline_only},
        {"wake_required": False, "baseline_only": baseline_only},
        {"wake_required": False, "baseline_only": baseline_only},
    ]


def test_short_command_keeps_exact_pcm_and_original_result():
    raw = pcm(3)

    class Model:
        async def transcribe(self, audio, **flags):
            assert audio is raw
            assert flags == {"wake_required": True, "baseline_only": False}
            return "  Hey Freefall, open Firefox. "

    result = asyncio.run(worker.transcribe_request(Model(), raw, wake_required=True, baseline_only=False))
    assert result == "  Hey Freefall, open Firefox. "


@pytest.mark.parametrize("ambiguous", ["", "[silence]"])
def test_unusable_segment_disables_the_complete_command(ambiguous):
    answers = iter(["Hey Freefall, open Firefox.", ambiguous, "Cancel that request."])

    class Model:
        async def transcribe(self, audio, **flags):
            return next(answers)

    result = asyncio.run(worker.transcribe_request(Model(), pcm(61), wake_required=True, baseline_only=False))
    assert not result
    assert next(answers) == "Cancel that request."
