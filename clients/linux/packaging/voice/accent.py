#!/usr/bin/env python3
"""Opt-in, local English speech calibration using fixed reading examples."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import ctypes
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import selectors
import signal
import stat
import subprocess
import sys
import time

RATE = 16000
SAMPLE_SECONDS = 5
TIME_LIMIT = 150
SPEEDS = (1.0, 0.94, 1.06)
RECOGNIZERS = ("whisper:small", "parakeet:v3")
READINGS = (
    "The quick brown fox jumps over the lazy dog.",
    "Three thirsty friends thought the weather was warm.",
    "Please bring fresh vegetables and a glass of water.",
    "Hey Freefall, the bright red train arrived.",
)
FILENAME = "voice-accent-profile.json"
MAX_FILE = 1024
RECORDER = ("/usr/bin/pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "-")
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


class CalibrationError(RuntimeError):
    pass


def words(text: str) -> list[str]:
    return re.findall(r"[a-z]+", text.casefold())


WORD_COUNT = sum(len(words(line)) for line in READINGS)


def distance(reference: list[str], hypothesis: list[str]) -> int:
    """Word-level Levenshtein distance, including omissions and insertions."""
    previous = list(range(len(hypothesis) + 1))
    for i, ref in enumerate(reference, 1):
        current = [i]
        for j, actual in enumerate(hypothesis, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (ref != actual)))
        previous = current
    return previous[-1]


def valid_profile(data: object) -> bool:
    if not isinstance(data, dict) or set(data) != {
        "recognizer",
        "speed",
        "examples",
        "words",
        "baseline_errors",
        "errors",
    }:
        return False
    if type(data["speed"]) not in (float, int) or data["speed"] not in SPEEDS:
        return False
    if type(data["recognizer"]) is not int or not 0 <= data["recognizer"] < len(RECOGNIZERS):
        return False
    if not all(type(data[key]) is int for key in ("examples", "words", "baseline_errors", "errors")):
        return False
    baseline, errors = data["baseline_errors"], data["errors"]
    standard = data["recognizer"] == 0 and data["speed"] == 1.0
    return (
        data["examples"] == len(READINGS)
        and data["words"] == WORD_COUNT
        and 0 <= errors <= WORD_COUNT // 4
        and errors <= baseline <= WORD_COUNT * 2
        and (standard and baseline == errors or not standard and baseline - errors >= 2)
    )


@contextmanager
def _directory(create: bool = False):
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not base.is_absolute():
        base = Path.home() / ".local/state"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # Open each ancestor without following a symlink, then use the verified
    # directory descriptors for all checks, reads, writes and replacements.
    fd = os.open("/", flags)
    try:
        for part in base.parts[1:]:
            if part == "..":
                raise PermissionError("Unsafe state directory")
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            sticky_root = info.st_uid == 0 and info.st_mode & stat.S_ISVTX
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise PermissionError("Unsafe state directory ancestor")
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError("Unsafe state directory")
        if create:
            try:
                os.mkdir("freefall", mode=0o700, dir_fd=fd)
            except FileExistsError:
                pass
        directory = os.open("freefall", flags, dir_fd=fd)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError("Unsafe voice state directory")
            fcntl.flock(directory, fcntl.LOCK_EX if create else fcntl.LOCK_SH)
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(fd)


def _read(directory: int):
    try:
        fd = os.open(FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise PermissionError("Unsafe speech profile")
        content = file.read(MAX_FILE + 1)
    if len(content) > MAX_FILE:
        return None
    try:
        data = json.loads(content)
    except (ValueError, UnicodeError, RecursionError):
        return None
    return data if valid_profile(data) else None


def load_profile() -> dict | None:
    try:
        with _directory() as directory:
            return _read(directory)
    except OSError:
        return None


def save_profile(data: dict) -> bool:
    if not valid_profile(data):
        return False
    try:
        with _directory(create=True) as directory:
            _read(directory)  # refuse to overwrite an unsafe file or symlink
            temporary = f".{FILENAME}.{secrets.token_hex(8)}"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as file:
                    os.fchmod(file.fileno(), 0o600)
                    json.dump(data, file, separators=(",", ":"))
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def forget() -> bool:
    try:
        with _directory() as directory:
            # Serialize reset against readers and writers on the existing dir.
            fcntl.flock(directory, fcntl.LOCK_EX)
            os.unlink(FILENAME, dir_fd=directory)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def adjust_pcm(pcm: bytes, speed: float) -> bytes:
    """Change speech pace and pitch together by a small, bounded factor."""
    if speed == 1.0:
        return pcm
    if speed not in SPEEDS:
        raise ValueError("Unsupported calibration speed")
    import numpy as np

    samples = np.frombuffer(pcm, dtype="<i2")
    positions = np.arange(0, len(samples), speed)
    adjusted = np.interp(positions, np.arange(len(samples)), samples)
    return np.rint(adjusted).astype("<i2").tobytes()


def apply_profile(pcm: bytes) -> bytes:
    profile = load_profile()
    return adjust_pcm(pcm, profile["speed"]) if profile else pcm


def usable_audio(pcm: bytes) -> bool:
    """Check signal quality before normalization could amplify noise."""
    import numpy as np

    if len(pcm) < 3 * RATE * 2 or len(pcm) % 2:
        return False
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
    if np.mean(np.abs(samples) >= 32000) > 0.02:
        return False
    frame_size = RATE // 50
    frames = samples[: len(samples) // frame_size * frame_size].reshape(-1, frame_size)
    centered = frames - frames.mean(axis=1, keepdims=True)
    levels = np.sqrt(np.mean(centered**2, axis=1))
    quiet, loud = np.percentile(levels, [15, 85])
    threshold = max(80, quiet * 3)
    active = np.count_nonzero(levels >= threshold) / len(levels)
    return bool(loud >= threshold and 0.18 <= active <= 0.95)


def choose_profile(scores: dict[float, list[int]], alternate: dict[float, list[int]] | None = None) -> dict | None:
    """Prefer the standard recognizer on ties; reject poorly recognized readings."""
    lengths = [len(words(line)) for line in READINGS]
    if set(scores) != set(SPEEDS) or any(len(scores[speed]) != len(lengths) for speed in SPEEDS):
        return None
    baseline = sum(scores[1.0])
    candidates = []
    for recognizer, measurements in enumerate((scores, alternate)):
        if measurements is None or set(measurements) != set(SPEEDS):
            continue
        for speed, errors_by_line in measurements.items():
            total = sum(errors_by_line)
            if len(errors_by_line) != len(lengths) or total > WORD_COUNT // 4:
                continue
            if not all(0 <= errors <= length // 2 for errors, length in zip(errors_by_line, lengths)):
                continue
            if (recognizer, speed) != (0, 1.0) and baseline - total < 2:
                continue
            candidates.append((total, recognizer, abs(speed - 1.0), speed))
    if not candidates:
        return None
    errors, recognizer, _, speed = min(candidates)
    result = {
        "recognizer": recognizer,
        "speed": speed,
        "examples": len(lengths),
        "words": WORD_COUNT,
        "baseline_errors": baseline,
        "errors": errors,
    }
    return result if valid_profile(result) else None


def report(event: str, text: str, detail: str = "") -> None:
    print(json.dumps({"event": event, "text": text, "detail": detail}), flush=True)


def bind_to_parent() -> None:
    parent = os.getppid()
    if parent == 1:
        raise SystemExit(1)
    if ctypes.CDLL(None, use_errno=True).prctl(1, int(signal.SIGTERM), 0, 0, 0):
        raise OSError(ctypes.get_errno(), "Cannot watch the coordinator process.")
    if os.getppid() != parent:
        raise SystemExit(1)


def recording(line: str, index: int) -> bytes:
    """Open the default PipeWire source and retain only a bounded PCM window."""
    proc = subprocess.Popen(
        ["/usr/bin/python3", "-I", "-c", RECORDER_LAUNCH, str(os.getpid()), *RECORDER],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            if not selector.select(3) or not os.read(proc.stdout.fileno(), 8192):
                raise CalibrationError("The microphone did not become ready.")
            report("status", f"Read aloud ({index}/{len(READINGS)}): {line}", "Speak now. You have five seconds.")
            pcm = bytearray()
            deadline = time.monotonic() + SAMPLE_SECONDS
            limit = RATE * SAMPLE_SECONDS * 2
            while len(pcm) < limit:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    break
                chunk = os.read(proc.stdout.fileno(), min(8192, limit - len(pcm)))
                if not chunk:
                    raise CalibrationError("The microphone stopped responding.")
                pcm.extend(chunk)
            return bytes(pcm[: len(pcm) & ~1])
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdout.close()


async def _score(model, samples, garbled, notify, recognizer: int) -> dict[float, list[int]]:
    scores = {speed: [] for speed in SPEEDS}
    for index, (line, pcm) in enumerate(zip(READINGS, samples), 1):
        notify(
            "status",
            f"Checking reading {index} of {len(READINGS)} locally ({recognizer + 1}).",
            "Calibration is processing. You can stop speaking.",
        )
        for speed in SPEEDS:
            text = await model.transcribe(adjust_pcm(pcm, speed), RATE)
            reference = words(line)
            errors = len(reference) * 2 if not text or garbled(text) else distance(reference, words(text))
            scores[speed].append(min(errors, len(reference) * 2))
            del text
    return scores


async def calibrate(model, prepare, garbled, *, record=recording, notify=report, alternate=None) -> dict | None:
    """Keep four short samples in private memory until both local models are scored."""
    notify("status", "Preparing the local speech calibration.", "Wait for the first reading prompt.")
    await model.warm()
    samples = []
    try:
        for index, line in enumerate(READINGS, 1):
            pcm = record(line, index)
            if not usable_audio(pcm):
                raise CalibrationError("The speech sample was too quiet, clipped, or noisy. Try again in a quiet room.")
            samples.append(prepare(pcm))
            del pcm
        standard = await _score(model, samples, garbled, notify, 0)
        alternative = None
        if alternate is not None:
            notify("status", "Preparing the second local speech recognizer.", "You can stop speaking.")
            try:
                await alternate.warm()
                alternative = await _score(alternate, samples, garbled, notify, 1)
            except Exception:
                # Optional local model failure does not invalidate Whisper results.
                alternative = None
        return choose_profile(standard, alternative)
    finally:
        samples.clear()


def timed_out(_signum, _frame) -> None:
    report("error", "Local speech calibration timed out. Please try again.")
    os._exit(1)


def main() -> int:
    if sys.argv[1:] == ["--forget"]:
        return 0 if forget() else 1
    if sys.argv[1:]:
        return 2
    try:
        bind_to_parent()
        # The hard deadline also covers native inference and model warmup.
        signal.signal(signal.SIGALRM, timed_out)
        signal.alarm(TIME_LIMIT)
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        from dictate import DictationError, garbled_transcript, prepare_microphone_audio
        from freefall.audio.local_speech import LocalSpeechError, LocalTranscription, installed

        try:
            alternative = None
            try:
                if installed(RECOGNIZERS[1]):
                    alternative = LocalTranscription(RECOGNIZERS[1], language_hint="en")
            except OSError:
                pass
            result = asyncio.run(
                calibrate(
                    LocalTranscription(RECOGNIZERS[0], language_hint="en"),
                    prepare_microphone_audio,
                    garbled_transcript,
                    alternate=alternative,
                )
            )
        except (DictationError, LocalSpeechError):
            raise CalibrationError("Local speech calibration could not read the samples.") from None
        if result is None:
            raise CalibrationError("The readings were not recognized reliably enough. Try again in a quiet room.")
        if not save_profile(result):
            raise CalibrationError("Could not save the local speech calibration.")
        if (result["recognizer"], result["speed"]) == (0, 1.0):
            report("done", "Calibration complete. The standard speech setting recognized your readings best.")
        else:
            report("done", "Calibration complete. A local speech adjustment improved recognition of your readings.")
        return 0
    except CalibrationError as exc:
        report("error", str(exc))
    except (OSError, RuntimeError, ValueError, ImportError):
        report("error", "Local speech calibration could not finish. Check your microphone and try again.")
    finally:
        signal.alarm(0)
    return 1


if __name__ == "__main__":
    sys.exit(main())
