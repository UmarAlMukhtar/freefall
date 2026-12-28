"""Enrollment is explicit, bounded and only commits complete readings."""

from pathlib import Path
import sys

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
import speaker_setup  # noqa: E402


class Profile:
    def __init__(self, exists=False):
        self.exists = exists
        self.saved = []

    def enabled(self):
        return self.exists

    def enroll(self, samples):
        self.saved.append(samples.copy())


def run(profile, clips):
    samples = iter(clips)
    seen = []
    events = []

    def record(line, index):
        seen.append((line, index))
        return next(samples)

    def notify(*args):
        events.append(args)

    kwargs = {
        "record": record,
        "notify": notify,
        "quality": lambda pcm, *, enrollment: pcm or None,
        "pause": lambda _seconds: None,
    }
    return kwargs, seen, events


def test_enroll_three_distinct_readings_and_private_notice():
    profile = Profile()
    clips = [b"first", b"second", b"third"]
    kwargs, seen, events = run(profile, clips)
    speaker_setup.enroll(profile, **kwargs)
    assert profile.saved == [clips]
    assert seen == list(zip(speaker_setup.READINGS, (1, 2, 3)))
    assert len(set(speaker_setup.READINGS)) == 3
    assert all(8 <= len(line.split()) <= 12 for line in speaker_setup.READINGS)
    assert "No audio is saved." in events[0][2]
    assert events[-1][0] == "done"
    assert all("first" not in str(event) for event in events)


def test_existing_profile_does_not_record_or_override():
    profile = Profile(exists=True)
    kwargs, seen, events = run(profile, [])
    with pytest.raises(speaker_setup.EnrollmentError, match="already exists"):
        speaker_setup.enroll(profile, **kwargs)
    assert not seen
    assert not events
    assert not profile.saved


def test_weak_reading_retried_once():
    profile = Profile()
    kwargs, seen, events = run(profile, [b"", b"first", b"second", b"third"])
    speaker_setup.enroll(profile, **kwargs)
    assert [index for _, index in seen] == [1, 1, 2, 3]
    assert profile.saved == [[b"first", b"second", b"third"]]
    assert events[-1][0] == "done"


def test_second_weak_reading_aborts_without_enrollment():
    profile = Profile()
    kwargs, seen, events = run(profile, [b"", b"first", b""])
    with pytest.raises(speaker_setup.EnrollmentError, match="too weak"):
        speaker_setup.enroll(profile, **kwargs)
    assert [index for _, index in seen] == [1, 1, 2]
    assert not profile.saved
    assert not any(event[0] == "done" for event in events)


def test_cancel_during_capture_never_enrolls():
    profile = Profile()
    kwargs, _, events = run(profile, [])

    def cancelled(_line, _index):
        raise SystemExit(1)

    kwargs["record"] = cancelled
    with pytest.raises(SystemExit):
        speaker_setup.enroll(profile, **kwargs)
    assert not profile.saved
    assert not any(event[0] == "done" for event in events)
