"""Hermetic calibration and numeric state tests (no microphone or network)."""

import asyncio
import importlib.util
import json
from pathlib import Path
import stat

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/accent.py"
spec = importlib.util.spec_from_file_location("voice_accent_under_test", SCRIPT)
accent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(accent)


@pytest.fixture
def state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "freefall" / accent.FILENAME


def valid_data(speed=0.94, errors=0):
    return {
        "recognizer": 0,
        "speed": speed,
        "examples": len(accent.READINGS),
        "words": accent.WORD_COUNT,
        "baseline_errors": 5,
        "errors": errors,
    }


def speech_like_pcm():
    t = np.arange(accent.RATE * 5) / accent.RATE
    samples = np.where((t > 0.5) & (t < 3.5), np.sin(t * 400 * np.pi) * 1500, 0)
    return samples.astype("<i2").tobytes()


def test_word_distance_counts_insertions_deletions_and_substitutions():
    assert accent.words("Three, THIRSTY friends.") == ["three", "thirsty", "friends"]
    assert accent.distance(["a", "b", "c"], ["a", "r", "c", "d"]) == 2
    assert accent.distance(["a", "b"], []) == 2


def test_baseline_tie_and_unreliable_samples_are_rejected():
    perfect = [0, 0, 0, 0]
    assert accent.choose_profile({speed: perfect for speed in accent.SPEEDS})["speed"] == 1.0
    assert accent.choose_profile({speed: [6, 6, 6, 6] for speed in accent.SPEEDS}) is None
    assert accent.choose_profile({1.0: [1, 0, 0, 0], 0.94: perfect, 1.06: [2] * 4})["speed"] == 1.0
    # Small aggregate error is insufficient if a reading is almost entirely wrong.
    assert accent.choose_profile({speed: [5, 0, 0, 0] for speed in accent.SPEEDS}) is None


def test_speed_changes_only_when_a_profile_exists(state_dir):
    original = speech_like_pcm()
    assert accent.apply_profile(original) is original
    assert accent.save_profile(valid_data())
    learned = accent.apply_profile(original)
    assert len(learned) > len(original)
    assert len(learned) % 2 == 0
    assert accent.forget()
    assert accent.apply_profile(original) is original


def test_profile_contains_only_valid_numeric_metrics_and_is_private(state_dir):
    data = valid_data()
    assert accent.save_profile(data)
    assert json.loads(state_dir.read_text()) == data == accent.load_profile()
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o600
    assert not accent.save_profile({**data, "speed": "0.94"})
    assert not accent.save_profile({**data, "audio": "private"})
    assert not accent.save_profile({**data, "examples": True})
    assert not accent.save_profile({**data, "recognizer": True})
    assert not accent.save_profile({**data, "recognizer": 2})
    assert not accent.save_profile({**data, "errors": 100})
    assert accent.load_profile() == data
    assert accent.forget()
    assert accent.forget()
    assert accent.load_profile() is None


def test_refuses_symlink_or_world_readable_profile(state_dir, tmp_path):
    assert accent.save_profile(valid_data())
    state_dir.chmod(0o644)
    assert accent.load_profile() is None
    assert not accent.save_profile(valid_data())
    state_dir.unlink()
    destination = tmp_path / "untouched.json"
    destination.write_text("untouched")
    state_dir.symlink_to(destination)
    assert accent.load_profile() is None
    assert not accent.save_profile(valid_data())
    assert destination.read_text() == "untouched"


def test_refuses_symlink_in_state_directory(monkeypatch, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("XDG_STATE_HOME", str(link / "nested"))
    assert not accent.save_profile(valid_data())
    assert not (real / "nested").exists()


def test_usable_audio_distinguishes_silence_and_clipping():
    assert accent.usable_audio(speech_like_pcm())
    assert not accent.usable_audio(bytes(accent.RATE * 10))
    saturated = np.tile(np.array([-32768, 32767], dtype="<i2"), accent.RATE * 2)
    assert not accent.usable_audio(saturated.tobytes())


def test_calibration_scores_all_candidates_and_never_returns_examples():
    sample = speech_like_pcm()
    records, events, lengths = [], [], []

    def record(line, index):
        records.append((line, index))
        return sample

    class Model:
        async def warm(self):
            events.append(("warm",))

        async def transcribe(self, pcm, rate):
            assert rate == accent.RATE
            line = accent.READINGS[len(lengths) // 3]
            speed = accent.SPEEDS[len(lengths) % 3]
            lengths.append(len(pcm))
            if speed == 0.94:
                return line
            return " ".join(accent.words(line)[1:])

    result = asyncio.run(
        accent.calibrate(
            Model(),
            lambda pcm: pcm,
            lambda text: False,
            record=record,
            notify=lambda *args: events.append(args),
        )
    )
    assert records == list(zip(accent.READINGS, range(1, 5)))
    assert len(lengths) == 12
    assert lengths[1] > lengths[0] > lengths[2]
    assert result == {**valid_data(), "baseline_errors": 4}
    assert all(type(value) in (float, int) for value in result.values())
    assert not any(" ".join(accent.words(line)[1:]) in str(events) for line in accent.READINGS)


def test_quiet_calibration_stops_before_any_decode():
    class Model:
        async def warm(self):
            pass

        async def transcribe(self, pcm, rate):
            pytest.fail("Quiet sample reached the decoder")

    with pytest.raises(accent.CalibrationError, match="too quiet"):
        asyncio.run(
            accent.calibrate(
                Model(),
                lambda pcm: pcm,
                lambda text: False,
                record=lambda *args: bytes(accent.RATE * 10),
                notify=lambda *args: None,
            )
        )


def test_model_selection_requires_real_improvement_and_preserves_baseline_ties():
    baseline = {speed: [1] * 4 for speed in accent.SPEEDS}
    alternate = {speed: [1] * 4 for speed in accent.SPEEDS}
    assert accent.choose_profile(baseline, alternate)["recognizer"] == 0
    alternate[1.0] = [0] * 4
    result = accent.choose_profile(baseline, alternate)
    assert result["recognizer"] == 1
    assert result["speed"] == 1.0
    assert result["baseline_errors"] == 4 and result["errors"] == 0


def test_optional_model_failure_keeps_working_whisper_results():
    class Model:
        def __init__(self):
            self.calls = 0

        async def warm(self):
            pass

        async def transcribe(self, pcm, rate):
            line = accent.READINGS[self.calls // 3]
            self.calls += 1
            return line

    class Broken:
        async def warm(self):
            raise RuntimeError("Unavailable optional recognizer")

    model = Model()
    result = asyncio.run(
        accent.calibrate(
            model,
            lambda pcm: pcm,
            lambda text: False,
            record=lambda *args: speech_like_pcm(),
            notify=lambda *args: None,
            alternate=Broken(),
        )
    )
    assert result["recognizer"] == 0 and result["speed"] == 1.0
    assert model.calls == 12


def test_worker_switches_only_on_profile_and_falls_back_after_model_error(monkeypatch):
    script = SCRIPT.with_name("transcribe.py")
    worker_spec = importlib.util.spec_from_file_location("accent_transcribe_worker", script)
    worker = importlib.util.module_from_spec(worker_spec)
    worker_spec.loader.exec_module(worker)
    profile = {**valid_data(1.0), "recognizer": 1}
    observations = []

    class Model:
        def __init__(self, name, **kwargs):
            self.name = name

        async def transcribe(self, pcm, rate):
            observations.append((self.name, len(pcm)))
            if self.name == "parakeet:v3":
                raise RuntimeError("Optional model failed")
            return "Open Firefox"

    monkeypatch.setattr(worker, "LocalTranscription", Model)
    monkeypatch.setattr(worker, "load_profile", lambda: profile)
    monkeypatch.setattr(worker, "installed", lambda _: True)
    recognizer = worker.Recognizer()
    sample = speech_like_pcm()
    assert asyncio.run(recognizer.transcribe(sample)) == "Open Firefox"
    assert asyncio.run(recognizer.transcribe(sample)) == "Open Firefox"
    assert [name for name, _ in observations] == ["parakeet:v3", "whisper:small", "whisper:small"]
    profile = None
    assert asyncio.run(recognizer.transcribe(sample)) == "Open Firefox"
    profile = {**valid_data(), "recognizer": 0}
    assert asyncio.run(recognizer.transcribe(sample)) == "Open Firefox"
    assert observations[-1] == ("whisper:small", len(accent.adjust_pcm(sample, 0.94)))
