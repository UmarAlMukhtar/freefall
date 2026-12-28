"""Private, opt-in speaker verification using local 16 kHz PCM."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from accent import _directory

FILENAME = "voice-speaker.json"
MEMORY_FILENAME = "spoken-memory-enabled"
MODEL = "3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
MODEL_BYTES = 29_596_979
MODEL_SHA256 = "98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5"
RATE = 16_000
DIM = 512
MAX_FILE = 32_768
CHECK_SCORE = 0.65
WINDOW_SCORE = 0.55
WINDOW_SAMPLES = round(1.1 * RATE)
WINDOW_STRIDE = round(0.55 * RATE)
ENROLL_SCORE = 0.55


def _read(directory: int):
    try:
        fd = os.open(FILENAME, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return None

    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or not 0 < info.st_size <= MAX_FILE
        ):
            raise ValueError("Unsafe voice enrollment")
        raw = file.read(MAX_FILE + 1)
    if len(raw) > MAX_FILE:
        raise ValueError("Invalid voice enrollment")
    data = json.loads(raw)
    if (
        not isinstance(data, dict)
        or set(data) != {"version", "centroid"}
        or type(data["version"]) is not int
        or data["version"] != 1
    ):
        raise ValueError("Invalid voice enrollment")
    vector = data["centroid"]
    if (
        not isinstance(vector, list)
        or len(vector) != DIM
        or any(type(value) not in (int, float) or not math.isfinite(value) or abs(value) > 1 for value in vector)
    ):
        raise ValueError("Invalid voice enrollment")
    if abs(math.sqrt(sum(v * v for v in vector)) - 1) > 0.001:
        raise ValueError("Invalid voice enrollment")
    return vector


def _load():
    try:
        with _directory() as directory:
            return _read(directory)
    except FileNotFoundError:
        return None


def _exists(directory: int) -> bool:
    try:
        os.stat(FILENAME, dir_fd=directory, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _memory_marker(directory: int) -> bool:
    try:
        fd = os.open(MEMORY_FILENAME, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        return (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_nlink == 1
            and info.st_size == 2
            and file.read(3) == b"1\n"
        )


def spoken_memory_enabled() -> bool:
    """Explicit memory consent is limited to sessions without a speaker profile."""
    try:
        with _directory() as directory:
            return not _exists(directory) and _memory_marker(directory)
    except OSError:
        return False


def _clear_memory(directory: int) -> None:
    try:
        os.unlink(MEMORY_FILENAME, dir_fd=directory)
    except FileNotFoundError:
        pass


def set_spoken_memory(enabled: bool) -> bool:
    import secrets

    if type(enabled) is not bool:
        return False
    try:
        with _directory(create=enabled) as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if not enabled:
                _clear_memory(directory)
                return True
            if _exists(directory):
                return False
            if _memory_marker(directory):
                return True
            temporary = f".{MEMORY_FILENAME}.{secrets.token_hex(16)}"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as file:
                    os.fchmod(file.fileno(), 0o600)
                    file.write(b"1\n")
                    file.flush()
                    os.fsync(file.fileno())
                # Refuse to replace a malformed or unsafe existing marker.
                os.link(temporary, MEMORY_FILENAME, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            finally:
                os.unlink(temporary, dir_fd=directory)
            return True
    except FileNotFoundError:
        return not enabled
    except OSError:
        return False


def _save(vector: list[float]) -> None:
    import secrets

    with _directory(create=True) as directory:
        if _exists(directory):
            raise ValueError("A voice enrollment already exists")
        temporary = f".{FILENAME}.{secrets.token_hex(16)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as file:
                os.fchmod(file.fileno(), 0o600)
                json.dump({"version": 1, "centroid": vector}, file, separators=(",", ":"), allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            # A hard link installs the complete file atomically and cannot replace an existing name.
            try:
                _clear_memory(directory)
                os.link(temporary, FILENAME, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                raise ValueError("A voice enrollment already exists") from None
        finally:
            os.unlink(temporary, dir_fd=directory)


def forget() -> bool:
    try:
        with _directory() as directory:
            fcntl.flock(directory, fcntl.LOCK_EX)
            if _exists(directory):
                _clear_memory(directory)
            os.unlink(FILENAME, dir_fd=directory)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def usable_audio(pcm: bytes, enrollment: bool = False):
    """Return bounded, silence-trimmed float32 PCM, or None for weak input."""
    import numpy as np

    if not isinstance(pcm, bytes) or len(pcm) % 2 or not 0 < len(pcm) <= 24 * RATE * 2:
        return None
    minimum = 1.5 if enrollment else 0.6
    high_floor, active_floor, noise_floor = (0.004, 0.003, 0.0005) if enrollment else (0.0015, 0.0008, 0.00025)
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    if len(samples) < minimum * RATE or np.mean(np.abs(samples) >= 0.97) > 0.01:
        return None
    frame = RATE // 50
    frames = samples[: len(samples) // frame * frame].reshape(-1, frame)
    centered = frames - frames.mean(axis=1, keepdims=True)
    levels = np.sqrt(np.mean(centered**2, axis=1))
    high = float(np.percentile(levels, 90))
    low = float(np.percentile(levels, 20))
    # The lower bound avoids amplifying near-digital-silence into voice.
    # Require dynamic range for stationary noise or sustained tones.
    if high < high_floor or high < 2.5 * max(low, noise_floor):
        return None
    active = np.flatnonzero(levels >= max(active_floor, high * 0.12, low * 2.5))
    if len(active) < minimum * 50:
        return None
    start = max(0, (int(active[0]) - 5) * frame)
    end = min(len(samples), (int(active[-1]) + 6) * frame)
    return samples[start:end]


def _speech_windows(audio):
    """Yield overlapping speech-rich spans, including the last full span."""
    import numpy as np

    if len(audio) <= WINDOW_SAMPLES:
        return
    last = len(audio) - WINDOW_SAMPLES
    starts = list(range(0, last + 1, WINDOW_STRIDE))
    if starts[-1] != last:
        starts.append(last)
    frame = RATE // 50
    for start in starts:
        window = audio[start : start + WINDOW_SAMPLES]
        frames = window[: len(window) // frame * frame].reshape(-1, frame)
        centered = frames - frames.mean(axis=1, keepdims=True)
        levels = np.sqrt(np.mean(centered**2, axis=1))
        if np.count_nonzero(levels >= max(0.0008, 0.08 * float(levels.max()))) >= 20:
            yield window


def _matches(vector, centroid, threshold: float) -> bool:
    score = sum(a * b for a, b in zip(vector, centroid, strict=True))
    return math.isfinite(score) and score >= threshold


class VoiceProfile:
    def __init__(self, model_dir: Path):
        self.model_dir = Path(model_dir)
        self._extractor = None

    def enabled(self) -> bool:
        try:
            with _directory() as directory:
                return _exists(directory)
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def _model(self):
        if self._extractor is None:
            import sherpa_onnx

            path = self.model_dir / MODEL
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as file:
                info = os.fstat(file.fileno())
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid not in (0, os.getuid())
                    or info.st_mode & 0o022
                    or info.st_size != MODEL_BYTES
                    or hashlib.file_digest(file, "sha256").hexdigest() != MODEL_SHA256
                ):
                    raise ValueError("Invalid speaker model")
                # Keep the validated file open through model initialization.
                config = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=f"/proc/self/fd/{file.fileno()}", num_threads=2, debug=False, provider="cpu"
                )
                extractor = sherpa_onnx.SpeakerEmbeddingExtractor(config)
            if extractor.dim != DIM:
                raise ValueError("Invalid speaker model")
            self._extractor = extractor
        return self._extractor

    def _embedding(self, pcm: bytes, enrollment: bool = False):
        audio = usable_audio(pcm, enrollment)
        return None if audio is None else self._embed_audio(audio)

    def _embed_audio(self, audio):
        import numpy as np

        model = self._model()
        stream = model.create_stream()
        stream.accept_waveform(RATE, audio)
        stream.input_finished()
        if not model.is_ready(stream):
            return None
        vector = np.asarray(model.compute(stream), dtype=np.float64)
        if vector.shape != (DIM,) or not np.isfinite(vector).all():
            raise ValueError("Invalid speaker embedding")
        norm = np.linalg.norm(vector)
        if not np.isfinite(norm) or norm < 1e-8:
            raise ValueError("Invalid speaker embedding")
        return vector / norm

    def check(self, pcm: bytes) -> str:
        try:
            centroid = _load()
            if centroid is None:
                return "off"
            audio = usable_audio(pcm)
            if audio is None:
                return "unknown"
            vector = self._embed_audio(audio)
            if vector is None or not _matches(vector, centroid, CHECK_SCORE):
                return "unknown"
            # Check overlapping speech-rich spans so one matching speaker
            # cannot authorize another voice elsewhere in the utterance.
            for window in _speech_windows(audio):
                segment = self._embed_audio(window)
                if segment is None or not _matches(segment, centroid, WINDOW_SCORE):
                    return "unknown"
            return "owner"
        except Exception:
            return "unavailable"

    def enroll(self, clips: list[bytes]) -> None:
        import numpy as np

        if self.enabled():
            raise ValueError("A voice enrollment already exists")
        if (
            not isinstance(clips, list)
            or not 3 <= len(clips) <= 8
            or any(not isinstance(clip, bytes) for clip in clips)
            or len(set(clips)) != len(clips)
        ):
            raise ValueError("Provide at least three different voice samples")
        try:
            vectors = [self._embedding(clip, enrollment=True) for clip in clips]
            if any(vector is None for vector in vectors):
                raise ValueError("Voice sample is weak or noisy")
            for i, vector in enumerate(vectors):
                for other in vectors[:i]:
                    if np.dot(vector, other) < ENROLL_SCORE:
                        raise ValueError("Voice samples sound inconsistent")
            centroid = np.mean(vectors, axis=0)
            centroid /= np.linalg.norm(centroid)
            if any(np.dot(vector, centroid) < CHECK_SCORE for vector in vectors):
                raise ValueError("Voice samples sound inconsistent")
            _save(centroid.tolist())
        except ValueError:
            raise
        except Exception:
            raise ValueError("Speaker verification is unavailable") from None


def main() -> int:
    if sys.argv[1:] == ["memory", "status"]:
        print("on" if spoken_memory_enabled() else "off")
        return 0
    if sys.argv[1:] == ["memory", "on"]:
        return 0 if set_spoken_memory(True) else 1
    if sys.argv[1:] == ["memory", "off"]:
        return 0 if set_spoken_memory(False) else 1
    if sys.argv[1:] == ["status"]:
        try:
            print("enabled" if _load() is not None else "off")
            return 0
        except Exception:
            print("unavailable")
            return 1
    if sys.argv[1:] == ["forget"]:
        return 0 if forget() else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
