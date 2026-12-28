#!/usr/bin/env python3
"""Local keyword spotting and bounded command recognition for Freefall."""

from __future__ import annotations

import argparse
from collections import deque
import ctypes
import json
import math
import os
from pathlib import Path
import queue
import re
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from draft_request import matches_shape as matches_draft_shape
finally:
    sys.path.pop(0)

RATE = 16000
FRAME_SAMPLES = 320  # 20 ms
FRAME_BYTES = FRAME_SAMPLES * 2
WAKE_FRAME_FLAG = 1 << 31
BASELINE_FRAME_FLAG = 1 << 30
PRE_ROLL_FRAMES = 125  # 2.5 seconds, in memory only
LEVEL_EVERY_FRAMES = 3
WAKE_PATTERN = re.compile(r"\b(?:(?P<address>hey)[\s,]+)?free[\s-]*fall\b", re.IGNORECASE)
WAKE_LEAD_IN = re.compile(r"^(?:(?:okay|ok|alright|well)[\s,.!?—–-]+)+", re.IGNORECASE)
WAKE_SEPARATORS = " \t\n,.:;!?–—-"
# The keyword spotter and an exact name in a short clip can confirm a
# standalone wake even if the transcript misheard its brief greeting.
MISHEARD_GREETING = re.compile(r"(?:hey|hi|hit|get|oh|kay|k|okay|ok)[ ,]+free[ -]*fall", re.I)
MISHEARD_COMPOUND = re.compile(r"^(?:here[ ,]+free[ -]*fall|every[ -]+fall)[ ,]*[,;:–—]\s*(?P<tail>.+)$", re.I)
QUESTION_START = re.compile(r"^(?:who|what|when|where|why|how|which)\b", re.I)
NEGATIVE_WORDS = frozenset({"no", "not", "never", "nothing", "don't", "dont", "cannot", "can't", "cant"})
WAKE_ONLY_CLIP_FRAMES = 300  # six seconds including pre-roll
WAKE_REFERENCE = re.compile(r"\b(?:say|said|saying|repeat|repeated|quote|quoted)\b|[\"“‘]")
SESSION_MAX_SECONDS = 15.0
SESSION_ONSET_FRAMES = 10  # 200 ms of consecutive speech
SESSION_QUIET_FLOOR_FRAMES = 25  # establish quiet background for weak speech
SESSION_QUIET_MIN_DB = -64.0
SESSION_QUIET_SNR_DB = 10.0
SESSION_QUIET_CHANGE_DB = 3.0  # reject steady noise below the ordinary threshold
SESSION_ROLL_FRAMES = 50  # one second, including the onset
KWS_FLOOR_TARGET_DB = -57.0
KWS_MAX_GAIN = 8.0
KWS_TARGET_PEAK = 0.15
KWS_MIN_FLOOR_FRAMES = 25  # half a second of raw input
WAKE_WAIT_FRAMES = 300  # six seconds to start a separate command
WAKE_HANDOFF_FRAMES = 100  # up to two seconds while the coordinator arms
WAKE_HANDOFF_SECONDS = 3.0  # bound the lifetime of the one-use wake handoff
SILENCE_FRAMES = 65  # 1.3 seconds, including natural clause pauses
BARGE_IN_SILENCE_FRAMES = 32  # 640 ms for an independently confirmed wake + stop
WAKE_SILENCE_FRAMES = 95  # allow a pause after an isolated wake name
INCOMPLETE_SILENCE_FRAMES = 145  # 2.9 seconds for an unfinished instruction
PREVIEW_INTERVAL_FRAMES = 120  # one speculative decode per 2.4 seconds of active speech
PREVIEW_MIN_FRAMES = 100  # at least two seconds of recorded audio
PREVIEW_MIN_VOICED_FRAMES = 75  # avoid decoding a short command twice
SPECULATIVE_QUIET_FRAMES = 8  # begin the likely final decode after 160 ms of quiet
SPECULATIVE_TAIL_LIMIT = -52.0  # only replace very quiet microphone frames
SPECULATIVE_TAIL_NOISE_MARGIN = 3.0
SPECULATIVE_TAIL_CEILING = -45.0
RETRY_MAX_FIRST_PASS = 4.0  # avoid a second inference when the backlog is aging
RETRY_SPEED = 0.94  # slightly slow the retry to separate closely spoken words
RETRY_SHORT_CLIP_FRAMES = 150  # three seconds of cropped audio
RETRY_PAD_FRAMES = 10  # 200 ms of context at each edge
MAX_FRAMES = 4500  # ninety seconds following recognition
FAST_DECODE_FRAMES = 1000  # limit speculative and retry work to short clips
QUEUE_FRAMES = 2000  # bounded audio during local transcription
BACKLOG_MAX_AGE = 8.0  # reject the entire backlog if its opening is stale
HEARTBEAT_INTERVAL = 2.0
SIGNAL_LOST_FRAMES = 8 * RATE // FRAME_SAMPLES
ZERO_FRAME = bytes(FRAME_BYTES)
URGENT_WAKE_COMMANDS = frozenset({"stop", "cancel", "stop that", "cancel request"})
CLAUSE_CONTINUATIONS = frozenset(
    {
        "a",
        "an",
        "and",
        "as",
        "at",
        "because",
        "but",
        "for",
        "from",
        "if",
        "in",
        "into",
        "of",
        "on",
        "or",
        "the",
        "then",
        "to",
        "with",
        "without",
        "what",
        "which",
        "who",
        "whose",
    }
)
VERB_PARTICLES = frozenset({"back", "down", "off", "on", "out", "over", "up"})
# A finished command can end in a particle, and literal dictation can end
# in any word. Extend a pause only for clear incomplete instructions.
INCOMPLETE_TAILS = frozenset({"a", "an", "the", "my", "your", "our", "their", "and", "then"})
COMMAND_START = re.compile(
    r"^(?:(?:okay|ok|please|now|so|actually|can you|could you|would you|will you|"
    r"just|i want you to)[\s,.!?—–-]+)*"
    r"(?P<action>open|launch|start|play|show|find|search|look|click|press|select|choose|focus|"
    r"switch|move|drag|highlight|point|draw|label|add|type|dictate|insert)\b",
    re.I,
)
MISSING_APP = re.compile(
    r"(?:(?:okay|ok|please|now|so|actually|hey|(?:can|could|would|will) you|"
    r"just|i want you to)[\s,.!?…—–-]+)*"
    r"(?:open(?:\s+up)?|launch)(?:\s+(?:the|my|this|that|a|an|your|our|their))?[\s.!?…]*",
    re.I,
)
EMIT_LOCK = threading.Lock()
RECORDER = ("/usr/bin/pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "-")
# Set a parent-death signal in a fresh interpreter before exec. This avoids
# preexec_fn in the process that owns the ONNX Runtime's native threads.
RECORDER_LAUNCH = """
import ctypes, os, signal, sys
parent = int(sys.argv[1])
if os.getppid() != parent:
    sys.exit(1)
if ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0):
    sys.exit(1)
if os.getppid() != parent:
    sys.exit(1)
os.execv(sys.argv[2], sys.argv[2:])
"""


def emit(event: str, **fields) -> None:
    with EMIT_LOCK:
        print(json.dumps({"event": event, **fields}, ensure_ascii=False), flush=True)


def bind_to_parent() -> None:
    """A crashed coordinator or listener must not leave its microphone open."""
    parent = os.getppid()
    if parent == 1:
        raise SystemExit(1)
    if ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Cannot watch the parent process.")
    if os.getppid() != parent:
        raise SystemExit(1)


def stop(_signum, _frame):
    raise KeyboardInterrupt


def model_path(directory: Path, name: str) -> str:
    exact = directory / (name + ".onnx")
    if exact.is_file():
        return str(exact)
    models = sorted(directory.glob(f"{name}*.onnx"))
    if not models:
        raise OSError("Wake model file unavailable.")
    return str(models[0])


class Spotter:
    def __init__(self, model_dir: Path):
        import sherpa_onnx

        self.model = sherpa_onnx.KeywordSpotter(
            tokens=str(model_dir / "tokens.txt"),
            encoder=model_path(model_dir, "encoder"),
            decoder=model_path(model_dir, "decoder"),
            joiner=model_path(model_dir, "joiner"),
            keywords_file=str(model_dir / "keywords.txt"),
            num_threads=2,
            sample_rate=RATE,
            provider="cpu",
            keywords_score=2.0,
            keywords_threshold=0.2,
        )
        self.reset()

    def reset(self):
        self.stream = self.model.create_stream()

    def feed(self, samples) -> bool:
        self.stream.accept_waveform(RATE, samples)
        while self.model.is_ready(self.stream):
            self.model.decode_stream(self.stream)
            detected = self.model.get_result(self.stream)
            if detected:
                self.model.reset_stream(self.stream)
                # Every configured pronunciation aliases to this one name.
                return detected.upper().replace(" ", "") == "FREEFALL"
        return False


class Transcriber:
    """Keep the local English model loaded, with a bounded per-request timeout."""

    def __init__(self, python: Path):
        self.python = python
        self.proc = None

    def start(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen(
            [str(self.python), "-u", "-I", str(Path(__file__).with_name("transcribe.py"))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def ask(self, pcm: bytes) -> str:
        return self._ask(pcm, 0)

    def ask_wake(self, pcm: bytes) -> str:
        return self._ask(pcm, WAKE_FRAME_FLAG)

    def ask_retry(self, pcm: bytes) -> str:
        # The retry clip already has a modified acoustic view. Do not apply
        # the learned tempo again or repeat the calibrated fallback.
        return self._ask(pcm, BASELINE_FRAME_FLAG)

    def _ask(self, pcm: bytes, flags: int) -> str:
        self.start()
        try:
            self.proc.stdin.write(struct.pack("<I", len(pcm) | flags) + pcm)
            self.proc.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(self.proc.stdout, selectors.EVENT_READ)
                if not selector.select(40):
                    raise TimeoutError
            response = json.loads(self.proc.stdout.readline())
            if not isinstance(response, dict) or "error" in response:
                raise ValueError
            return str(response.get("text", "")).strip()
        except (BrokenPipeError, OSError, TimeoutError, ValueError):
            self.close()
            raise RuntimeError("Local English transcription is unavailable. Try again.") from None

    def close(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdin.close()
        proc.stdout.close()


def command_after_wake(text: str, *, leading_only: bool = False) -> str | None:
    """Never pass speech preceding the activation phrase into a request.

    Remove an independently recognized wake name and immediately repeated
    names. Keep all later mentions as part of the request. A follow-up after
    an isolated wake name permits ordinary command text, so only strip a
    wake name at the beginning of that follow-up.
    """
    if leading_only:
        text = text.lstrip(WAKE_SEPARATORS)
        match = WAKE_PATTERN.match(text)
    else:
        text = WAKE_LEAD_IN.sub("", text.lstrip(WAKE_SEPARATORS))
        # A bare app name may open a request at its beginning. Mid-sentence
        # occurrences of "free fall" need the explicit "hey" address.
        match = WAKE_PATTERN.match(text)
        if match is None:
            match = next(
                (
                    candidate
                    for candidate in WAKE_PATTERN.finditer(text)
                    if candidate["address"] and not wake_reference(text[: candidate.start()])
                ),
                None,
            )
    if not match:
        return None
    remainder = text[match.end() :].lstrip(WAKE_SEPARATORS)
    while adjacent := WAKE_PATTERN.match(remainder):
        remainder = remainder[adjacent.end() :].lstrip(WAKE_SEPARATORS)
    if matches_draft_shape(remainder):
        return remainder
    return remainder.strip(WAKE_SEPARATORS)


def wake_reference(prefix: str) -> bool:
    return bool(WAKE_REFERENCE.search(prefix.casefold()) or prefix.rstrip().endswith("'"))


def command_words(text: str) -> list[str]:
    return re.findall(r"\b[\w']+\b", text.casefold())


def unfinished_command(text: str | None) -> bool:
    if text and MISSING_APP.fullmatch(text):
        return True
    if not text or not (start := COMMAND_START.match(text)):
        return False
    action = start["action"].casefold()
    payload = command_words(text[start.end() :])
    if action in {"type", "dictate", "insert"}:
        return not payload or (action == "insert" and payload == ["text"])
    if action in {"open", "launch", "search", "click", "press"} and (
        not payload or (action == "open" and payload == ["up"]) or (action == "search" and payload == ["for"])
    ):
        return True
    return bool(payload and payload[-1] in INCOMPLETE_TAILS)


def corroborated_compound_wake(original: str, recovered: str, command: str | None) -> bool:
    """Allow a corrected address only when both readings heard the same request."""
    first = MISHEARD_COMPOUND.fullmatch(original.strip())
    address = WAKE_PATTERN.match(recovered.lstrip(WAKE_SEPARATORS))
    if first is None or address is None or not address["address"] or not command:
        return False
    tail = first["tail"]
    if wake_reference(tail) or wake_reference(command):
        return False
    if not (COMMAND_START.match(tail) or QUESTION_START.match(tail)) or unfinished_command(command):
        return False
    original_tail = " ".join(tail.rstrip(WAKE_SEPARATORS).casefold().replace("’", "'").split())
    recovered_tail = " ".join(command.rstrip(WAKE_SEPARATORS).casefold().replace("’", "'").split())
    words = command_words(original_tail)
    return original_tail == recovered_tail and len(words) >= 2 and not NEGATIVE_WORDS.intersection(words)


def retry_completes(previous: str | None, recovered: str | None) -> bool:
    if not recovered or unfinished_command(recovered):
        return previous is None and recovered == ""
    if not previous or not unfinished_command(previous):
        return True
    # If a modified acoustic view changes the command instead of adding
    # the missing ending, ask the user to speak again.
    prefix = command_words(previous)
    new = command_words(recovered)
    return len(new) > len(prefix) and new[: len(prefix)] == prefix


def level_db(samples) -> float:
    power = float((samples * samples).mean())
    return max(-120.0, 10.0 * math.log10(power)) if power > 0.0 else -120.0


class Listener:
    """Only the small KWS frontend runs before waking. Command clips never leave RAM."""

    def __init__(
        self,
        spotter: Spotter,
        transcriber: Transcriber,
        check_audio=lambda: None,
        *,
        worker=None,
        profile=None,
        continuous=False,
        continuous_enabled=None,
    ):
        self.spotter = spotter
        self.transcriber = transcriber
        self.check_audio = check_audio
        self.profile = profile
        self.continuous = continuous
        self.continuous_enabled = continuous_enabled
        self.pre_roll = deque(maxlen=PRE_ROLL_FRAMES)
        self.noise_db = -60.0
        self.idle_levels = deque(maxlen=PRE_ROLL_FRAMES)
        self.kws_levels = deque(maxlen=PRE_ROLL_FRAMES)
        self.state = "idle"
        self.audio = bytearray()
        self.frames = 0
        self.quiet = 0
        self.extend_endpoint = False
        self.resumed_after_decode = False
        self.speculative_quiet = 0
        self.voiced = 0
        self.peak = -120.0
        self.token = None
        self.session_deadline = 0.0
        self.session_start = 0.0
        self.discard_before = 0.0
        self.last_capture = 0.0
        self.onset = deque(maxlen=SESSION_ROLL_FRAMES)
        self.onset_count = 0
        self.wait_for_quiet = False
        self.quiet_before_rearm = 0
        self.wake_handoff = None
        self.handoff_audio = []
        self.onset_levels = deque(maxlen=SESSION_ONSET_FRAMES)
        self.session_threshold = None
        self.poll_control = lambda: None
        self.worker = worker
        self.preview = None
        self.candidate = None
        self.preview_frame = 0
        self.last_preview = ""
        self.utterance_generation = 0

    def report(self, event: str, **fields) -> None:
        if self.token is not None:
            fields["token"] = self.token
        emit(event, **fields)

    def arm(self, token: int, deadline: float | None, now: float) -> None:
        if self.continuous_enabled is not None:
            self.continuous = self.continuous_enabled()
        if (
            self.state != "idle"
            or token <= 0
            or (
                not self.continuous
                if deadline is None
                else not math.isfinite(deadline) or not 0 < deadline - now <= SESSION_MAX_SECONDS
            )
        ):
            emit("expired", token=token)
            return
        boundary = self.wake_handoff
        handoff_audio = self.handoff_audio
        self.reset()
        replay = deadline is None and boundary is not None and 0 <= now - boundary <= WAKE_HANDOFF_SECONDS
        if deadline is not None:
            self.wait_for_quiet = False
        elif boundary is not None and not replay:
            self.wait_for_quiet = True
            self.quiet_before_rearm = 0
        self.token = token
        self.discard_before = boundary if replay else now
        self.wait_for_session_speech(self.discard_before, deadline)
        if replay:
            for captured_at, pcm in handoff_audio:
                self.feed(pcm, captured_at=captured_at)

    def wait_for_session_speech(self, now: float, deadline: float | None) -> None:
        self.clear_preview()
        self.state = "armed"
        self.frames = 0
        self.session_start = now
        self.session_deadline = deadline
        self.onset.clear()
        self.onset_count = 0
        self.onset_levels.clear()
        self.session_threshold = None
        if deadline is None:
            self.report("armed", continuous=True)
        else:
            self.report("armed", deadline=deadline)

    def cancel(self) -> None:
        # An expired follow-up's cancellation can arrive while a fresh KWS
        # request is opening. Only the earlier, tokened session can be cancelled.
        if self.token is not None:
            self.discard_before = time.monotonic()
            self.reset()
        self.clear_wake_handoff()

    def clear_wake_handoff(self):
        self.wake_handoff = None
        self.handoff_audio = []

    def clear_preview(self):
        self.preview = self.candidate = None
        self.preview_frame = 0
        self.speculative_quiet = 0
        self.extend_endpoint = False
        self.last_preview = ""
        if self.worker is not None:
            self.worker.discard()

    def reset(self) -> None:
        self.clear_preview()
        self.clear_wake_handoff()
        self.utterance_generation += 1
        self.state = "idle"
        self.token = None
        self.onset.clear()
        self.onset_count = 0
        self.onset_levels.clear()
        self.session_threshold = None
        self.audio.clear()
        self.pre_roll.clear()
        self.spotter.reset()

    def begin(self, state: str, pcm: bytes = b"") -> None:
        self.clear_preview()
        self.state = state
        self.audio = bytearray(pcm)
        self.frames = self.voiced = self.quiet = 0
        self.resumed_after_decode = False
        self.peak = -120
        self.report("wake")
        # The worker imports the inference runtime while the user speaks.
        if self.worker is None:
            self.transcriber.start()

    def recognize(self, pcm, ask):
        if self.worker is not None:
            return self.wait_for_job(self.worker.submit(pcm, ask))
        return ask(pcm)

    def wait_for_job(self, job):
        generation = self.utterance_generation
        deadline = time.monotonic() + 42
        while not job.done.wait(0.05):
            self.check_audio()
            self.poll_control()
            if generation != self.utterance_generation:
                raise UtteranceCancelled
            if time.monotonic() >= deadline:
                raise RuntimeError("Local English transcription is unavailable. Try again.")
        return job.result()

    def recognition_method(self):
        return (
            getattr(self.transcriber, "ask_wake", self.transcriber.ask)
            if self.state == "wake"
            else self.transcriber.ask
        )

    def classify_speaker(self, pcm):
        if self.profile is None:
            return "off"
        try:
            result = self.profile.check(pcm)
        except Exception:
            return "unavailable"
        return result if result in ("off", "owner", "unknown", "unavailable") else "unavailable"

    def can_clarify_app(self, text, state, *, eof):
        if (
            eof
            or not self.voiced
            or self.quiet < INCOMPLETE_SILENCE_FRAMES
            or not MISSING_APP.fullmatch(text)
            or os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local"
            or not (state in {"wake", "followup"} or state == "session" and self.token is not None)
        ):
            return False
        # A recognized standalone wake is required to enter "followup".
        # Do not allow an incomplete phrase to stand in for speaker matching.
        try:
            return self.profile is None or self.profile.enabled() is False
        except Exception:
            return False

    def previews_allowed(self, job):
        if self.profile is None:
            return True
        try:
            return self.profile.enabled() is False or getattr(job, "speaker", None) == "owner"
        except Exception:
            return False

    def show_preview(self, job):
        if not job.done.is_set() or job.failed:
            return
        # The same captured prefix must verify independently before it can
        # be displayed. A previous verified prefix cannot authorize this one.
        if not self.previews_allowed(job):
            if self.last_preview:
                self.report("partial", text="")
                self.last_preview = ""
            return
        text = job.text.strip()
        if self.state == "wake":
            text = command_after_wake(text) or ""
        else:
            after_wake = command_after_wake(text, leading_only=True)
            if after_wake is not None:
                text = after_wake
        # Keep private dictation out of live previews. Only dispatch's final
        # transcript can invoke a command.
        if (
            not text
            or len(text) > 2000
            or MISSING_APP.fullmatch(text)
            or re.search(r"\b(?:type|dictate|insert|password|passphrase|pin|secret|credential|token)\b", text, re.I)
        ):
            if self.last_preview:
                self.report("partial", text="")
                self.last_preview = ""
            return
        if text != self.last_preview:
            self.report("partial", text=text)
            self.last_preview = text

    def submit_preview(self, pcm, verify_length=None):
        if self.profile is not None:
            return self.worker.submit(
                pcm, self.recognition_method(), verify=self.classify_speaker, verify_length=verify_length
            )
        return self.worker.submit(pcm, self.recognition_method())

    def preview_speech(self, db, active, silence_limit):
        if self.worker is None:
            return
        if len(self.audio) + max(0, silence_limit - self.quiet) * FRAME_BYTES > FAST_DECODE_FRAMES * FRAME_BYTES:
            if self.preview is not None or self.candidate is not None or self.last_preview:
                if self.last_preview:
                    self.report("partial", text="")
                self.clear_preview()
            return
        tail_limit = max(
            SPECULATIVE_TAIL_LIMIT,
            min(SPECULATIVE_TAIL_CEILING, self.noise_db + SPECULATIVE_TAIL_NOISE_MARGIN),
        )
        quiet_tail = not active and db <= tail_limit
        # A soft consonant may count as quiet for the general endpoint
        # yet still be too strong to replace with zeros.
        self.speculative_quiet = self.speculative_quiet + 1 if quiet_tail else 0
        if self.candidate is not None and not quiet_tail:
            # Any resumed speech or elevated trailing noise invalidates the
            # projected endpoint, including an internal pause.
            self.candidate = None
            self.worker.discard()
            if self.last_preview:
                self.report("partial", text="")
                self.last_preview = ""
        if self.preview is not None and self.preview.done.is_set():
            self.show_preview(self.preview)
            self.preview = None
        if self.candidate is not None and self.candidate.done.is_set():
            self.show_preview(self.candidate)
        # KWS can fire after a short request has already ended. Its pre-roll
        # still contains the whole clip and requires the same ASR wake check.
        if self.speculative_quiet == SPECULATIVE_QUIET_FRAMES and (self.voiced >= 5 or self.state == "wake"):
            pcm = bytes(self.audio) + ZERO_FRAME * (silence_limit - self.quiet)
            self.preview = None
            self.candidate = self.submit_preview(pcm, verify_length=len(self.audio))
        elif (
            active
            and self.preview is None
            and self.frames >= PREVIEW_MIN_FRAMES
            and self.voiced >= PREVIEW_MIN_VOICED_FRAMES
            and self.frames - self.preview_frame >= PREVIEW_INTERVAL_FRAMES
        ):
            self.preview_frame = self.frames
            self.preview = self.submit_preview(bytes(self.audio))

    def retry_clip(self, pcm: bytes) -> bytes | None:
        # Only remove silence at the outside edges. Preserve every frame
        # between the first and last detected speech, including pauses.
        if not FRAME_BYTES * 5 <= len(pcm) <= FRAME_BYTES * (FAST_DECODE_FRAMES - SILENCE_FRAMES):
            return None
        import numpy as np

        threshold = max(SESSION_QUIET_MIN_DB, self.noise_db + SESSION_QUIET_SNR_DB)
        active_frames = []
        for offset in range(0, len(pcm), FRAME_BYTES):
            samples = np.frombuffer(pcm[offset : offset + FRAME_BYTES], dtype="<i2").astype(np.float32)
            if len(samples) and level_db(samples / 32768.0) >= threshold:
                active_frames.append(offset)
        if len(active_frames) < 5:
            return None
        padding = RETRY_PAD_FRAMES * FRAME_BYTES
        start = max(0, active_frames[0] - padding)
        end = min(len(pcm), active_frames[-1] + FRAME_BYTES + padding)
        # Short wake requests benefit from additional leading silence.
        # Keep the longer commands close to their original onset.
        leading_frames = 8 if end - start < RETRY_SHORT_CLIP_FRAMES * FRAME_BYTES else 2
        clip = ZERO_FRAME * leading_frames + pcm[start:end]
        samples = np.frombuffer(clip, dtype="<i2")
        # A second acoustic view of closely joined words may resolve the
        # wake name. Keep the first pass and its original timing untouched.
        return (
            np.interp(np.arange(0, len(samples) - 1, RETRY_SPEED), np.arange(len(samples)), samples)
            .astype("<i2")
            .tobytes()
        )

    def finish(self, *, eof: bool = False) -> None:
        state = self.state
        repaired_wake = False
        pcm = bytes(self.audio)
        self.audio.clear()
        if not pcm:
            self.report("empty", reason="no_request" if state == "followup" else "unintelligible")
            self.reset()
            return
        self.report("thinking")
        generation = self.utterance_generation
        try:
            started = time.monotonic()
            ask = self.recognition_method()
            if self.candidate is not None and not eof and not self.candidate.failed:
                try:
                    text = self.wait_for_job(self.candidate)
                except CaptureError:
                    raise
                except RuntimeError:
                    text = self.recognize(pcm, ask)
            else:
                text = self.recognize(pcm, ask)
            # Capture loss invalidates the clip even if inference succeeds.
            self.check_audio()
            self.poll_control()
            if generation != self.utterance_generation:
                return
            previous = command_after_wake(text) if state == "wake" else text.strip()
            mentioned_wake = (
                state == "wake"
                and previous is None
                and any(
                    wake_reference(text[: match.start()]) for match in WAKE_PATTERN.finditer(text) if match["address"]
                )
            )
            misheard_wake_only = (
                self.continuous
                and state == "wake"
                and previous is None
                and MISHEARD_GREETING.fullmatch(text.strip(WAKE_SEPARATORS)) is not None
            )
            repaired_wake = misheard_wake_only and len(pcm) <= WAKE_ONLY_CLIP_FRAMES * FRAME_BYTES
            incomplete = unfinished_command(previous)
            if (
                incomplete
                and not eof
                and self.worker is not None
                and not self.resumed_after_decode
                and self.quiet < INCOMPLETE_SILENCE_FRAMES
                and self.frames < MAX_FRAMES - 1
                and time.monotonic() - (self.last_capture or started) < BACKLOG_MAX_AGE
            ):
                # A speculative decode may be unavailable at the initial
                # endpoint. Keep the original PCM so the reader's queued
                # audio can complete it within the existing quiet budget.
                self.audio.extend(pcm)
                self.clear_preview()
                self.extend_endpoint = True
                self.resumed_after_decode = True
                self.report("wake")
                return
            needs_retry = previous is None or incomplete or (state != "wake" and not previous)
            if (
                needs_retry
                and not mentioned_wake
                and not misheard_wake_only
                and time.monotonic() - started < RETRY_MAX_FIRST_PASS
            ):
                retry = self.retry_clip(pcm)
                if retry is not None:
                    recovered = self.recognize(retry, getattr(self.transcriber, "ask_retry", self.transcriber.ask))
                    self.check_audio()
                    self.poll_control()
                    if generation != self.utterance_generation:
                        return
                    candidate = command_after_wake(recovered) if state == "wake" else recovered.strip()
                    # Open-conversation recovery requires agreement on the
                    # command. Timed mode permits a separately heard address.
                    allow_recovery = (
                        state != "wake"
                        or previous is not None
                        or candidate == ""
                        or (self.continuous and corroborated_compound_wake(text, recovered, candidate))
                        or (not self.continuous and command_after_wake(recovered, leading_only=True) == candidate)
                    )
                    if allow_recovery and retry_completes(previous, candidate):
                        text = recovered
        except UtteranceCancelled:
            return
        except CaptureError:
            raise
        except RuntimeError as exc:
            self.poll_control()
            if generation != self.utterance_generation:
                return
            self.report("error", message=str(exc))
            self.reset()
            return
        if state == "wake":
            recognized = bool(text.strip())
            text = "" if repaired_wake else command_after_wake(text)
            if text is None:
                self.report("empty", reason="wake_unconfirmed" if recognized else "unintelligible")
                self.reset()
                return
            if not text:
                if eof:
                    self.report("empty", reason="no_request")
                    self.reset()
                elif self.continuous:
                    self.reset()
                    if 0 < time.monotonic() - self.last_capture <= WAKE_HANDOFF_SECONDS:
                        self.wake_handoff = self.last_capture
                    self.report("empty", reason="wake_only")
                else:
                    self.begin("followup")
                return
        else:
            followup = command_after_wake(text, leading_only=True)
            if followup is not None:
                text = followup
            if state == "session" and followup == "" and not eof:
                now = time.monotonic()
                deadline = None if self.session_deadline is None else now + WAKE_WAIT_FRAMES * FRAME_SAMPLES / RATE
                self.wait_for_session_speech(self.last_capture, deadline)
                return
        if unfinished_command(text):
            reason = "incomplete_app_launch" if self.can_clarify_app(text, state, eof=eof) else "incomplete_request"
            self.report("empty", reason=reason)
            self.reset()
            return
        if text:
            speaker = self.classify_speaker(pcm)
            if self.profile is not None:
                # Verification can run inference too. Recheck the capture and
                # cancellation state before exposing any completed utterance.
                self.check_audio()
                self.poll_control()
                if generation != self.utterance_generation:
                    return
            if speaker == "off":
                self.report("command", text=text)
            else:
                self.report("command", text=text, speaker="owner" if speaker == "owner" else "guest")
        else:
            self.report("empty", reason="no_request" if followup is not None else "unintelligible")
        self.reset()

    def kws_samples(self, samples, db: float):
        """Raise quiet wake input only, using the recent raw noise floor."""
        import numpy as np

        self.kws_levels.append(db)
        gain = KWS_MAX_GAIN
        if len(self.kws_levels) >= KWS_MIN_FLOOR_FRAMES:
            levels = sorted(self.kws_levels)
            floor = levels[len(levels) // 5]
            gain = min(gain, max(1.0, 10 ** ((KWS_FLOOR_TARGET_DB - floor) / 20)))
        peak = float(np.max(np.abs(samples)))
        gain = min(gain, max(1.0, KWS_TARGET_PEAK / max(0.001, peak)))
        return samples * gain

    def report_level(self, db: float) -> None:
        if self.frames % LEVEL_EVERY_FRAMES == 0:
            self.report("level", value=round(min(1.0, max(0.0, (db + 60.0) / 42.0)), 3))

    def feed(self, pcm: bytes, *, captured_at: float | None = None) -> None:
        import numpy as np

        if captured_at is not None:
            if captured_at <= self.discard_before:
                return
            self.last_capture = captured_at
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        db = level_db(samples)
        threshold = max(-49.0, self.noise_db + 6.0)
        voiced = db >= threshold
        if self.state == "session" and self.session_threshold is not None:
            threshold = min(threshold, self.session_threshold)
            voiced = db >= threshold
        if self.state == "armed":
            ordinary_threshold = threshold
            # A user-opened conversation can recognize quieter speech when we
            # have sampled the microphone's background level. Require a
            # stronger SNR and changing levels for this additional path.
            if len(self.idle_levels) >= SESSION_QUIET_FLOOR_FRAMES:
                floor = sorted(self.idle_levels)[len(self.idle_levels) // 5]
                threshold = min(threshold, max(SESSION_QUIET_MIN_DB, floor + SESSION_QUIET_SNR_DB))
                voiced = db >= threshold
            captured_at = time.monotonic() if captured_at is None else captured_at
            if captured_at <= self.session_start:
                return
            if time.monotonic() - captured_at > BACKLOG_MAX_AGE:
                self.report("expired")
                self.discard_before = time.monotonic()
                self.reset()
                return
            # Only fresh audio can start a session. A candidate beginning
            # before the deadline may complete the short onset confirmation.
            if (
                self.session_deadline is not None
                and captured_at > self.session_deadline
                and (not self.onset_count or not voiced)
            ):
                self.report("expired")
                self.reset()
                return
            if self.wait_for_quiet:
                self.quiet_before_rearm = self.quiet_before_rearm + 1 if not voiced else 0
                if self.quiet_before_rearm < SESSION_ONSET_FRAMES:
                    return
                self.wait_for_quiet = False
                self.quiet_before_rearm = 0
            self.frames += 1
            self.report_level(db)
            self.onset.append(pcm)
            self.onset_count = self.onset_count + 1 if voiced else 0
            if voiced:
                self.onset_levels.append(db)
            else:
                self.onset_levels.clear()
            if not voiced:
                self.idle_levels.append(db)
                if len(self.idle_levels) >= 75:
                    levels = sorted(self.idle_levels)
                    self.noise_db = levels[len(levels) // 5]
            if self.onset_count >= SESSION_ONSET_FRAMES:
                ordinary_onset = min(self.onset_levels) >= ordinary_threshold
                changing_quiet_onset = max(self.onset_levels) - min(self.onset_levels) >= SESSION_QUIET_CHANGE_DB
                if not ordinary_onset and not changing_quiet_onset:
                    return
                try:
                    self.begin("session", b"".join(self.onset))
                except (OSError, RuntimeError):
                    self.report("error", message="Local English transcription is unavailable. Try again.")
                    self.reset()
                    return
                self.session_threshold = threshold if not ordinary_onset else None
                self.frames = len(self.onset)
                self.voiced = self.onset_count
                self.peak = db
                self.onset.clear()
            return
        if self.state == "idle":
            if self.wake_handoff is not None:
                if (
                    captured_at is not None
                    and self.wake_handoff < captured_at
                    and time.monotonic() - self.wake_handoff <= WAKE_HANDOFF_SECONDS
                    and len(self.handoff_audio) < WAKE_HANDOFF_FRAMES
                ):
                    self.handoff_audio.append((captured_at, pcm))
                    return
                # Never start from the suffix of an overflowing handoff.
                self.clear_wake_handoff()
                self.wait_for_quiet = True
                self.quiet_before_rearm = 0
                return
            self.pre_roll.append(pcm)
            if self.spotter.feed(self.kws_samples(samples, db)):
                if self.continuous_enabled is not None:
                    self.continuous = self.continuous_enabled()
                self.begin("wake", b"".join(self.pre_roll))
                self.pre_roll.clear()
            else:
                # A low percentile of recent idle levels estimates stationary
                # noise even when it is louder than the original threshold.
                self.idle_levels.append(db)
                if len(self.idle_levels) >= 75:
                    levels = sorted(self.idle_levels)
                    self.noise_db = levels[len(levels) // 5]
            return

        self.frames += 1
        self.audio.extend(pcm)
        self.peak = max(self.peak, db)
        # Ignore steady, substantially quieter background noise after speech.
        active = voiced and (self.peak < -37 or db >= self.peak - 26)
        if active:
            self.voiced += 1
            self.quiet = 0
            self.extend_endpoint = False
        else:
            self.quiet += 1
        self.report_level(db)
        if self.state == "followup" and self.voiced < 5:
            if self.frames >= WAKE_WAIT_FRAMES:
                self.report("empty", reason="no_request")
                self.reset()
            return
        silence_limit = WAKE_SILENCE_FRAMES if self.state == "wake" and self.voiced < 5 else SILENCE_FRAMES
        self.preview_speech(db, active, silence_limit)
        if self.ready_to_finish(silence_limit):
            self.finish()
        elif self.frames >= MAX_FRAMES:
            if self.continuous:
                self.wait_for_quiet = True
                self.quiet_before_rearm = 0
            self.report("empty", reason="too_long")
            self.reset()

    def ready_to_finish(self, silence_limit: int) -> bool:
        job = self.candidate
        if self.quiet >= silence_limit:
            if self.quiet < INCOMPLETE_SILENCE_FRAMES and self.frames < MAX_FRAMES - 1:
                if self.extend_endpoint:
                    return False
                # Give the in-flight transcript a bounded chance to show the
                # endpoint was mid-sentence. Remember that past this check:
                # a weak consonant can invalidate the speculative transcript
                # without reaching the threshold that resets quiet time.
                if job is not None and not job.failed:
                    if not job.done.is_set():
                        return False
                    command = command_after_wake(job.text) if self.state == "wake" else job.text.strip()
                    self.extend_endpoint = unfinished_command(command)
                    if self.extend_endpoint:
                        return False
            return True
        if (
            self.state != "wake"
            or self.quiet < BARGE_IN_SILENCE_FRAMES
            or job is None
            or not job.done.is_set()
            or job.failed
        ):
            return False
        command = command_after_wake(job.text, leading_only=True)
        if not command or unfinished_command(command):
            return False
        if command.casefold() in URGENT_WAKE_COMMANDS:
            return True
        if self.quiet < SILENCE_FRAMES or not job.text.rstrip().endswith((".", "?", "!")):
            return False
        # Late KWS can leave an entire request in pre-roll. Keep the longer
        # wake pause if it still sounds like an unfinished instruction.
        words = command_words(command)
        if len(words) < 2 or words[-1] in CLAUSE_CONTINUATIONS:
            return False
        return len(words) >= 3 or words[-1] not in VERB_PARTICLES


class CaptureError(RuntimeError):
    pass


class UtteranceCancelled(Exception):
    pass


class MicrophoneReader:
    """Drain PipeWire continuously while Whisper processes a command."""

    def __init__(self, stream):
        self.stream = stream
        self.frames = queue.Queue(maxsize=QUEUE_FRAMES)
        self.stopped = threading.Event()
        self.failed = threading.Event()
        self.failure = ""
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def fail(self, message: str) -> None:
        if self.stopped.is_set():
            return
        self.failure = message
        self.failed.set()
        emit("recording_error", message=message)

    def check(self) -> None:
        if self.failed.is_set():
            raise CaptureError(self.failure)

    def read(self) -> None:
        pending = bytearray()
        last_heartbeat = time.monotonic()
        zero_frames = 0
        signal_lost = False
        try:
            with selectors.DefaultSelector() as input_ready:
                input_ready.register(self.stream, selectors.EVENT_READ)
                while not self.stopped.is_set():
                    if not input_ready.select(8):
                        self.fail("The microphone is not providing audio. Check your input device.")
                        return
                    raw = self.stream.read(FRAME_BYTES - len(pending))
                    if not raw:
                        self.fail("The microphone disconnected. Reconnect it or resume listening.")
                        return
                    pending.extend(raw)
                    if len(pending) == FRAME_BYTES:
                        try:
                            now = time.monotonic()
                            self.frames.put_nowait((now, bytes(pending)))
                            # Only exact digital silence indicates this failure.
                            # Even very quiet microphone noise counts as signal.
                            if pending == ZERO_FRAME:
                                if not signal_lost:
                                    zero_frames += 1
                                    if zero_frames >= SIGNAL_LOST_FRAMES:
                                        emit("signal_lost")
                                        signal_lost = True
                            else:
                                zero_frames = 0
                                if signal_lost:
                                    emit("signal_restored")
                                    signal_lost = False
                            if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                                emit("heartbeat")
                                last_heartbeat = now
                        except queue.Full:
                            self.fail("The microphone command took too long. Please wake Freefall again.")
                            return
                        pending.clear()
        except (OSError, ValueError):
            self.fail("The microphone disconnected. Reconnect it or resume listening.")

    def next_frame(self) -> bytes:
        return self.next_timed_frame()[1]

    def next_timed_frame(self) -> tuple[float, bytes]:
        while not self.stopped.is_set():
            self.check()
            try:
                frame = self.frames.get(timeout=0.25)
                self.frames.task_done()
                return frame
            except queue.Empty:
                continue
        raise KeyboardInterrupt

    def discard_stale_backlog(self) -> bool:
        """Keep complete, recent audio captured after the command endpoint."""
        self.check()
        with self.frames.mutex:
            if not self.frames.queue:
                return False
            first_received, _ = self.frames.queue[0]
            if time.monotonic() - first_received <= BACKLOG_MAX_AGE:
                return False
            # If the opening is stale, a recent suffix may contain a wake
            # name or command fragment without the corresponding beginning.
            # Discard the whole backlog, atomically with the reader.
            self.frames.unfinished_tasks -= len(self.frames.queue)
            self.frames.queue.clear()
            return True


class ControlInput:
    """Nonblocking line protocol, enabled only for the real recorder."""

    def __init__(self, stream, listener: Listener):
        self.fd = stream.fileno()
        os.set_blocking(self.fd, False)
        self.listener = listener
        self.pending = bytearray()
        self.discard_line = False

    def poll(self) -> None:
        try:
            raw = os.read(self.fd, 4096)
        except BlockingIOError:
            return
        if not raw:
            self.listener.cancel()
            return
        for byte in raw:
            if byte == 10:
                if not self.discard_line:
                    self.handle(bytes(self.pending))
                self.pending.clear()
                self.discard_line = False
            elif not self.discard_line:
                self.pending.append(byte)
                if len(self.pending) > 128:
                    self.pending.clear()
                    self.discard_line = True

    def handle(self, line: bytes) -> None:
        if line == b"cancel":
            self.listener.cancel()
            return
        if match := re.fullmatch(rb"arm_open ([1-9][0-9]{0,19})", line):
            self.listener.arm(int(match[1]), None, time.monotonic())
            return
        match = re.fullmatch(rb"arm ([1-9][0-9]{0,19}) ([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)", line)
        if match:
            self.listener.arm(int(match[1]), float(match[2]), time.monotonic())


def run(args) -> int:
    spotter = Spotter(args.model_dir)
    transcriber = Transcriber(args.python)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import preferences
    from preview import PreviewWorker
    from speaker import VoiceProfile

    worker = PreviewWorker(transcriber)

    def continuous_enabled():
        return (
            os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
            and preferences.load().get("continuous_followup") is True
        )

    listener = Listener(
        spotter, transcriber, worker=worker, profile=VoiceProfile(args.model_dir), continuous_enabled=continuous_enabled
    )
    recorder = None
    reader = None
    stream = sys.stdin.buffer
    try:
        if not args.stdin_pcm:
            try:
                recorder = subprocess.Popen(
                    ["/usr/bin/python3", "-I", "-c", RECORDER_LAUNCH, str(os.getpid()), *RECORDER],
                    stdout=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
            except OSError:
                emit("recording_error", message="Could not start the microphone. Check your input device.")
                return 1
            stream = recorder.stdout
            reader = MicrophoneReader(stream)
            listener.check_audio = reader.check
            if getattr(args, "control_stdin", False):
                control = ControlInput(sys.stdin.buffer, listener)
                listener.poll_control = control.poll
        if args.stdin_pcm:
            emit("ready")
        buffer = bytearray()
        microphone_ready = args.stdin_pcm
        while True:
            captured_at = None
            if reader is not None:
                captured_at, raw = reader.next_timed_frame()
                captured_at -= FRAME_SAMPLES / RATE
                listener.poll_control()
            else:
                raw = stream.read(FRAME_BYTES - len(buffer))
            if not raw:
                if listener.state != "idle":
                    listener.finish(eof=True)
                return 0
            buffer.extend(raw)
            if len(buffer) < FRAME_BYTES:
                continue
            if not microphone_ready:
                microphone_ready = True
                emit("ready")
            before = listener.state
            listener.feed(bytes(buffer), captured_at=captured_at)
            buffer.clear()
            # Preserve complete post-endpoint audio during local transcription
            # for both an immediate second wake and an isolated wake's follow-up.
            if reader is not None and before != "idle" and listener.state in ("idle", "followup", "armed"):
                if reader.discard_stale_backlog():
                    if listener.state == "followup":
                        listener.report("empty", reason="no_request")
                        listener.reset()
                    elif listener.state == "armed":
                        listener.report("expired")
                        listener.reset()
    finally:
        if reader is not None:
            reader.stopped.set()
        if recorder is not None:
            if recorder.poll() is None:
                recorder.terminate()
                try:
                    recorder.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    recorder.kill()
                    recorder.wait()
            if reader is not None:
                reader.thread.join(timeout=1)
            recorder.stdout.close()
        listener.reset()
        worker.close()


def main() -> int:
    installed = Path.home() / ".local/opt/freefall"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, default=installed / "wake/model")
    parser.add_argument("--python", type=Path, default=installed / "venv/bin/python")
    input_mode = parser.add_mutually_exclusive_group()
    input_mode.add_argument("--stdin-pcm", action="store_true", help="Read synthetic raw PCM from stdin.")
    input_mode.add_argument(
        "--control-stdin", action="store_true", help="Read conversational session controls from stdin."
    )
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        bind_to_parent()
        return run(args)
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except CaptureError:
        return 1
    except RuntimeError as exc:
        emit("error", message=str(exc))
        return 1
    except (OSError, ValueError, TypeError):
        emit("error", message="Could not start local wake listening. Check the microphone and model.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
