#!/usr/bin/env python3
"""Private framed PCM-to-text worker for the Freefall voice listener.

Requests are a 4-byte little-endian PCM byte count followed by that many
16 kHz mono PCM16 bytes. Its high bits identify wake-required and baseline
retry frames. Responses are newline-delimited JSON. No audio or transcripts
are written to files.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
from pathlib import Path
import re
import signal
import struct
import sys
import unicodedata

import numpy as np

# The existing local dictation and speech engine live in the installed GUI.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from accent import RECOGNIZERS, adjust_pcm, load_profile
from dictate import DictationError, garbled_transcript, prepare_microphone_audio
from freefall.audio.local_speech import LocalSpeechError, LocalTranscription, installed
from listener import BASELINE_FRAME_FLAG, WAKE_FRAME_FLAG, command_after_wake

RATE = 16000
MAX_PCM = RATE * 2 * 100
SINGLE_CLIP_SAMPLES = RATE * 23
MIN_SPLIT_SAMPLES = RATE * 16
MAX_SPLIT_SAMPLES = RATE * 22
MIN_FINAL_SAMPLES = RATE * 5
SPLIT_STEP_SAMPLES = RATE // 50
QUIET_WINDOW_SAMPLES = RATE * 6 // 50
SOUND_ANNOTATION = re.compile(r"\[([^\[\]]+)\]|\(([^()]+)\)")


def usable_transcript(text: str) -> bool:
    """Reject stand-alone noise captions while leaving spoken text intact."""
    if not text.strip() or garbled_transcript(text):
        return False

    remaining = SOUND_ANNOTATION.sub("", text)
    return any(
        not (char.isspace() or char in "♪♫♬♩♭♯" or unicodedata.category(char).startswith("P")) for char in remaining
    )


def bind_to_parent() -> None:
    parent = os.getppid()
    if parent == 1:
        raise SystemExit(1)
    if ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Cannot watch the listener process.")
    if os.getppid() != parent:
        raise SystemExit(1)


def respond(message: dict) -> None:
    # Keep the worker protocol on stdout; never print input or result again.
    print(json.dumps(message, ensure_ascii=False), flush=True)


def read_exact(stream, count: int) -> bytes | None:
    data = stream.read(count)
    return data if len(data) == count else None


class Recognizer:
    """Retain the selected local model until the opt-in profile changes."""

    def __init__(self):
        self.models = [LocalTranscription(spec, language_hint="en") for spec in RECOGNIZERS]
        self.profile = None
        self.profile_failed = False

    async def warm(self) -> None:
        """Load the user's current local model before the first PCM frame."""
        profile = load_profile()
        self.profile = profile
        self.profile_failed = False
        recognizer = profile["recognizer"] if profile else 0
        if recognizer:
            try:
                if installed(RECOGNIZERS[recognizer]):
                    await self.models[recognizer].warm()
                    return
            except Exception:
                # Transcription already falls back to the standard model if
                # the optional calibrated model fails. Keep that behavior.
                self.profile_failed = True
        try:
            await self.models[0].warm()
        except Exception:
            # Prewarming is opportunistic. An actual request still gets its
            # normal load attempt and reports any failure via the PCM protocol.
            pass

    async def transcribe(self, pcm: bytes, *, wake_required: bool = False, baseline_only: bool = False) -> str:
        profile = load_profile()
        if profile != self.profile:
            self.profile = profile
            self.profile_failed = False
        if profile and not baseline_only and not self.profile_failed:
            recognizer, speed = profile["recognizer"], profile["speed"]
            if (recognizer, speed) != (0, 1.0):
                try:
                    if recognizer == 0 or installed(RECOGNIZERS[recognizer]):
                        adjusted = adjust_pcm(pcm, speed)
                        result = await self.models[recognizer].transcribe(adjusted, RATE)
                        # A wake clip still needs an independently recognized
                        # wake name. Retry the untouched PCM with the standard
                        # model if adaptation lost that name or produced no text.
                        if usable_transcript(result) and (not wake_required or command_after_wake(result) is not None):
                            return result
                except Exception:
                    # Leave the standard model resident for a failing profile
                    # until a later reset or calibration changes the selection.
                    self.profile_failed = True
        return await self.models[0].transcribe(pcm, RATE)


def speech_segments(pcm: bytes):
    """Cut once near a quiet boundary without dropping or repeating samples."""
    samples = np.frombuffer(pcm, dtype="<i2")
    half_window = QUIET_WINDOW_SAMPLES // 2

    def boundary_energy(index):
        window = samples[index - half_window : index + half_window].astype(np.float32)
        return float(np.dot(window, window))

    start = 0
    while len(samples) - start > SINGLE_CLIP_SAMPLES:
        latest = min(start + MAX_SPLIT_SAMPLES, len(samples) - MIN_FINAL_SAMPLES)
        preferred = start + RATE * 20
        _, _, stop = min(
            (boundary_energy(index), abs(index - preferred), index)
            for index in range(start + MIN_SPLIT_SAMPLES, latest + 1, SPLIT_STEP_SAMPLES)
        )
        yield pcm[2 * start : 2 * stop]
        start = stop
    yield pcm[2 * start :]


async def transcribe_request(model, pcm: bytes, *, wake_required: bool, baseline_only: bool) -> str:
    # Whisper's frontend truncates longer windows at 30 seconds. Leave
    # room for slower pronunciation calibration when dividing the audio.
    if len(pcm) <= 2 * SINGLE_CLIP_SAMPLES:
        return await model.transcribe(pcm, wake_required=wake_required, baseline_only=baseline_only)
    parts = []
    for index, segment in enumerate(speech_segments(pcm)):
        text = await model.transcribe(segment, wake_required=wake_required and index == 0, baseline_only=baseline_only)
        if not usable_transcript(text):
            # A missing segment could change the intent of the request.
            return ""
        parts.append(text)
    return " ".join(parts)


async def run() -> None:
    model = Recognizer()
    source = sys.stdin.buffer
    if warm := getattr(model, "warm", None):
        await warm()
    while True:
        header = read_exact(source, 4)
        if header is None:
            return
        (frame,) = struct.unpack("<I", header)
        wake_required = bool(frame & WAKE_FRAME_FLAG)
        baseline_only = bool(frame & BASELINE_FRAME_FLAG)
        length = frame & ~(WAKE_FRAME_FLAG | BASELINE_FRAME_FLAG)
        if (wake_required and baseline_only) or length < RATE // 5 or length > MAX_PCM or length % 2:
            return
        pcm = read_exact(source, length)
        if pcm is None:
            return
        text = ""
        try:
            pcm = prepare_microphone_audio(pcm)
            text = " ".join(
                (await transcribe_request(model, pcm, wake_required=wake_required, baseline_only=baseline_only)).split()
            )
            respond({"text": text if usable_transcript(text) else ""})
        except DictationError:
            respond({"text": ""})
        except (LocalSpeechError, OSError, RuntimeError, ValueError):
            respond({"error": "Local English transcription failed."})
        finally:
            # The worker stays warm between requests. Release references to
            # each request's PCM and transcript as soon as the reply is sent.
            del pcm, text


def main() -> int:
    bind_to_parent()
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
