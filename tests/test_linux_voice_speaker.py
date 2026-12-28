"""Local speaker verification privacy and acceptance boundaries."""

import importlib.util
import json
from pathlib import Path
import stat
import sys

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/speaker.py"
sys.path.insert(0, str(SCRIPT.parent))
spec = importlib.util.spec_from_file_location("voice_speaker_under_test", SCRIPT)
speaker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(speaker)
sys.path.pop(0)


@pytest.fixture
def enrollment(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    profile = speaker.VoiceProfile(tmp_path / "model")
    owner = np.zeros(speaker.DIM)
    owner[1] = 1
    stranger = np.zeros(speaker.DIM)
    stranger[2] = 1
    monkeypatch.setattr(profile, "_embedding", lambda pcm, enrollment=False: stranger if pcm == b"other" else owner)
    monkeypatch.setattr(
        speaker, "usable_audio", lambda pcm: np.zeros(speaker.RATE) if pcm == b"other" else np.ones(speaker.RATE)
    )
    monkeypatch.setattr(profile, "_embed_audio", lambda audio: owner if audio[0] else stranger)
    return profile, tmp_path / "state" / "freefall" / speaker.FILENAME


def test_first_enrollment_and_check(enrollment):
    profile, path = enrollment
    assert not profile.enabled()
    assert profile.check(b"first") == "off"
    profile.enroll([b"first", b"second", b"third"])
    assert profile.enabled()
    assert profile.check(b"first") == "owner"
    assert profile.check(b"other") == "unknown"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert set(json.loads(path.read_text())) == {"version", "centroid"}
    original = path.read_bytes()
    with pytest.raises(ValueError):
        profile.enroll([b"four", b"five", b"six"])
    assert path.read_bytes() == original
    assert speaker.forget()
    assert profile.check(b"first") == "off"


def test_inconsistent_or_repeated_enrollment(enrollment):
    profile, path = enrollment
    with pytest.raises(ValueError):
        profile.enroll([b"first", b"second", b"other"])
    assert not path.exists()
    with pytest.raises(ValueError):
        profile.enroll([b"first"] * 3)
    assert not path.exists()


@pytest.mark.parametrize("kind", ["invalid-json", "symlink", "public", "wrong-vector", "nan"])
def test_corrupt_profiles_fail_closed(enrollment, kind):
    profile, path = enrollment
    profile.enroll([b"first", b"second", b"third"])
    if kind == "symlink":
        path.unlink()
        path.symlink_to(path.parent / "nonexistent")
    elif kind == "invalid-json":
        path.write_text("{}")
    elif kind == "wrong-vector":
        path.write_text(json.dumps({"version": 1, "centroid": [0] * speaker.DIM}))
    elif kind == "nan":
        path.write_text(json.dumps({"version": 1, "centroid": [float("nan")] * speaker.DIM}))
    else:
        path.chmod(0o644)
    assert profile.enabled()
    assert profile.check(b"first") == "unavailable"
    with pytest.raises(ValueError):
        profile.enroll([b"four", b"five", b"six"])
    assert speaker.forget()
    assert not profile.enabled()


def test_bad_signal_rejected():
    rate = speaker.RATE
    assert speaker.usable_audio(bytes(rate * 6)) is None
    assert speaker.usable_audio(np.full(rate * 3, 32767, dtype="<i2").tobytes()) is None
    noise = np.random.default_rng(14).normal(0, 1000, rate * 4).astype("<i2").tobytes()
    assert speaker.usable_audio(noise) is None
    assert speaker.usable_audio(bytes(rate)) is None


@pytest.mark.parametrize("segment_score, result", [(0.54, "unknown"), (0.56, "owner"), (None, "unknown")])
@pytest.mark.parametrize("reject_at", [1, 3, 5])
def test_long_utterance_requires_matching_voice_throughout(enrollment, monkeypatch, segment_score, result, reject_at):
    profile, _ = enrollment
    profile.enroll([b"first", b"second", b"third"])
    t = np.arange(speaker.RATE * 3) / speaker.RATE
    audio = (0.1 * np.sin(t * 2 * np.pi * 200)).astype(np.float32)
    monkeypatch.setattr(speaker, "usable_audio", lambda pcm: audio)
    owner = np.zeros(speaker.DIM)
    owner[1] = 1
    calls = []

    def embed(part):
        calls.append(part)
        if len(calls) != reject_at + 1:
            return owner
        if segment_score is None:
            return None
        segment = np.zeros(speaker.DIM)
        segment[1] = segment_score
        segment[2] = np.sqrt(1 - segment_score**2)
        return segment

    monkeypatch.setattr(profile, "_embed_audio", embed)
    assert profile.check(b"mixed") == result
    if result == "owner":
        assert len(calls) == 6
        assert np.array_equal(calls[-1], audio[-speaker.WINDOW_SAMPLES :])
    else:
        assert len(calls) == reject_at + 1


def test_short_quiet_speech_allowed_only_for_verification():
    t = np.arange(speaker.RATE) / speaker.RATE
    signal = (np.sin(t * 2 * np.pi * 200) * 120).astype("<i2")
    pcm = bytes(speaker.RATE) + signal.tobytes() + bytes(speaker.RATE)
    assert speaker.usable_audio(pcm) is not None
    assert speaker.usable_audio(pcm, enrollment=True) is None


@pytest.mark.parametrize("active_seconds, accepted", [(1.48, False), (1.5, True)])
def test_enrollment_active_audio_boundary(active_seconds, accepted):
    t = np.arange(round(speaker.RATE * active_seconds)) / speaker.RATE
    signal = (np.sin(t * 2 * np.pi * 200) * 2500).astype("<i2")
    pcm = bytes(speaker.RATE) + signal.tobytes() + bytes(speaker.RATE)
    assert (speaker.usable_audio(pcm, enrollment=True) is not None) is accepted


def test_spoken_memory_defaults_off_and_toggles(enrollment):
    _, path = enrollment
    marker = path.parent / speaker.MEMORY_FILENAME
    assert not speaker.spoken_memory_enabled()
    assert speaker.set_spoken_memory(False)
    assert speaker.set_spoken_memory(True)
    assert speaker.set_spoken_memory(True)
    assert speaker.spoken_memory_enabled()
    assert marker.read_bytes() == b"1\n"
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert speaker.set_spoken_memory(False)
    assert not speaker.spoken_memory_enabled()
    assert not marker.exists()


@pytest.mark.parametrize("kind", ["symlink", "public", "wrong-content"])
def test_spoken_memory_unsafe_marker_is_off(enrollment, kind):
    _, path = enrollment
    marker = path.parent / speaker.MEMORY_FILENAME
    assert speaker.set_spoken_memory(True)
    if kind == "symlink":
        marker.unlink()
        marker.symlink_to(path.parent / "missing")
    elif kind == "public":
        marker.chmod(0o644)
    else:
        marker.write_text("yes")
    assert not speaker.spoken_memory_enabled()
    assert not speaker.set_spoken_memory(True)
    assert speaker.set_spoken_memory(False)


def test_spoken_memory_enrollment_clears_consent(enrollment):
    profile, path = enrollment
    assert speaker.set_spoken_memory(True)
    profile.enroll([b"first", b"second", b"third"])
    assert not speaker.spoken_memory_enabled()
    assert not (path.parent / speaker.MEMORY_FILENAME).exists()
    assert not speaker.set_spoken_memory(True)
    assert speaker.forget()
    assert not speaker.spoken_memory_enabled()


def test_spoken_memory_corrupt_enrollment_still_blocks(enrollment):
    _, path = enrollment
    assert speaker.set_spoken_memory(True)
    path.symlink_to(path.parent / "missing")
    assert not speaker.spoken_memory_enabled()
    assert not speaker.set_spoken_memory(True)
    assert speaker.forget()
    assert not speaker.spoken_memory_enabled()


def test_memory_status_cli(enrollment, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "memory", "status"])
    assert speaker.main() == 0
    assert capsys.readouterr().out == "off\n"
    assert speaker.set_spoken_memory(True)
    assert speaker.main() == 0
    assert capsys.readouterr().out == "on\n"
