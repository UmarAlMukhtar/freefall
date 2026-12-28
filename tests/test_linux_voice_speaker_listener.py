"""Speaker verification applies independently to each complete local request."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
spec = importlib.util.spec_from_file_location("speaker_listener", SOURCE)
voice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(voice)


class Transcriber:
    text = "Hey Freefall, what time is it"

    def start(self):
        pass

    def ask(self, _pcm):
        return self.text


class Profile:
    def __init__(self, *results):
        self.results = iter(results)
        self.clips = []

    def enabled(self):
        return True

    def check(self, pcm):
        self.clips.append(pcm)
        result = next(self.results)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def captured(monkeypatch):
    events = []
    monkeypatch.setattr(voice, "emit", lambda event, **fields: events.append((event, fields)))
    return events


def make_listener(profile):
    return voice.Listener(SimpleNamespace(reset=lambda: None), Transcriber(), profile=profile)


def request(listener, state="wake", pcm=b"\x10\x00" * 2000):
    listener.begin(state, pcm)
    listener.finish()


@pytest.mark.parametrize(
    "result,expected",
    [
        ("off", {}),
        ("owner", {"speaker": "owner"}),
        ("unknown", {"speaker": "guest"}),
        ("unavailable", {"speaker": "guest"}),
        (ValueError(), {"speaker": "guest"}),
    ],
)
def test_complete_audio_checked_once(captured, result, expected):
    profile = Profile(result)
    listener = make_listener(profile)
    pcm = b"\x10\x00" * 2000
    request(listener, pcm=pcm)
    assert captured[-1] == ("command", {"text": "what time is it", **expected})
    assert profile.clips == [pcm]


def test_matching_wake_does_not_authorize_next_request(captured):
    profile = Profile("owner", "unknown")
    listener = make_listener(profile)
    request(listener)
    listener.transcriber.text = "open calculator"
    request(listener, state="session")
    assert [fields["speaker"] for event, fields in captured if event == "command"] == ["owner", "guest"]
    assert len(profile.clips) == 2


def test_enrollment_suppresses_unverified_partial(captured):
    listener = make_listener(Profile("unknown"))
    listener.begin("wake")
    listener.show_preview(
        SimpleNamespace(done=SimpleNamespace(is_set=lambda: True), failed=False, text="Hey Freefall, what time is it")
    )
    assert not any(event == "partial" for event, _ in captured)
    request(listener)
    assert captured[-1][1]["speaker"] == "guest"


def test_cancellation_during_speaker_check_prevents_dispatch(captured):
    listener = make_listener(None)
    profile = Profile("owner")
    listener.profile = profile
    original = profile.check

    def cancel(pcm):
        listener.cancel()
        return original(pcm)

    profile.check = cancel
    listener.token = 7
    request(listener, state="session")
    assert not any(event == "command" for event, _ in captured)
    assert listener.state == "idle"


def test_owner_preview_is_provisional(captured):
    listener = make_listener(Profile("unknown"))
    listener.begin("wake")
    result = SimpleNamespace(
        done=SimpleNamespace(is_set=lambda: True),
        failed=False,
        text="Hey Freefall, what time is it",
        speaker="owner",
    )
    listener.show_preview(result)
    assert captured[-1] == ("partial", {"text": "what time is it"})
    result.speaker = "unknown"
    listener.show_preview(result)
    assert captured[-1] == ("partial", {"text": ""})
    request(listener)
    assert captured[-1][1]["speaker"] == "guest"


def test_preview_verifies_original_snapshot_only(captured):
    listener = make_listener(Profile("owner"))
    jobs = []
    listener.worker = SimpleNamespace(
        submit=lambda pcm, ask, **kwargs: jobs.append((pcm, ask, kwargs)),
        discard=lambda: None,
    )
    listener.begin("wake")
    original = b"\x10\x00" * 2000
    padded = original + b"\x00\x00" * 2000
    listener.submit_preview(padded, verify_length=len(original))
    assert len(jobs) == 1
    pcm, _, kwargs = jobs[0]
    assert kwargs["verify"](pcm[: kwargs["verify_length"]]) == "owner"
    assert listener.profile.clips == [original]
