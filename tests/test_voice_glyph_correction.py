"""Keep speech-name correction on the reviewed local launch route."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def fixture(monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "clients/linux/packaging/voice"))
    monkeypatch.setenv("FREEFALL_ASSISTANT_BACKEND", "local")
    monkeypatch.setenv("FREEFALL_GLYPH_SHELL", "fixture")
    monkeypatch.setenv("FREEFALL_VOICE_STOP_ID", "fixture")
    import action
    import freefall_voice
    import gesture_review
    import gestures
    import native_view

    monkeypatch.setattr(freefall_voice, "voice_screen_requested", lambda: True)
    monkeypatch.setattr(freefall_voice, "SessionLockCheck", lambda: lambda **_: False)
    monkeypatch.setattr(gestures.preferences, "load", lambda: {"reviewed_gestures": True})
    snapshot = SimpleNamespace(same_view=lambda other: other is snapshot)
    monkeypatch.setattr(gestures, "capture_target", lambda **_: snapshot)
    monkeypatch.setattr(gesture_review, "review_launch", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(native_view, "View", lambda *_: nullcontext(SimpleNamespace(cancelled=lambda: False)))
    return action


@pytest.mark.parametrize("condition", ["exact", "spacing", "saved", "missing", "ambiguous", "unavailable"])
def test_voice_glyph_exact_then_bounded_correction(fixture, monkeypatch, condition):
    action = fixture
    lookups = []
    launched = []
    reports = []
    utterance_name = "spoti fy" if condition in {"exact", "spacing", "ambiguous", "unavailable"} else "spody frame"
    desktop = ("spotify.desktop", "Spotify", object())

    def lookup(name):
        lookups.append(name)
        if name == "spotify" or (name == utterance_name and condition == "exact"):
            return desktop
        if condition == "ambiguous":
            return "More than one app matches that name."
        if condition == "unavailable":
            return "Could not use the installed app."
        return action.local_actions.MissingApp(name)

    def activate(entry, *, check, **_kwargs):
        check()
        launched.append(entry)
        return "Opened Spotify."

    monkeypatch.setattr(action.local_actions, "glyph_entry", lookup)
    monkeypatch.setattr(action.local_actions, "launch_glyph_entry", activate)
    monkeypatch.setattr(action.speech_names, "recall", lambda _: "spotify" if condition == "saved" else "")
    action._visible_app_launch(
        utterance_name,
        lambda *event, **meta: reports.append((event, meta)),
        recognize_spoken_app=True,
    )
    assert lookups == [utterance_name] + (["spotify"] if condition in {"spacing", "saved"} else [])
    if condition in {"exact", "spacing", "saved"}:
        assert launched == [desktop]
        assert reports[-1][0][:2] == ("done", "Opened Spotify.")
    else:
        assert not launched
        assert reports[-1][0][0] == "error"
        if condition == "missing":
            assert action.speech_names.valid_key(reports[-1][1]["unknown_app_key"])
        else:
            assert "unknown_app_key" not in reports[-1][1]


@pytest.mark.parametrize("outcome", ["verified", "cancelled", "no_gate"])
def test_explicit_app_correction_uses_visible_launch_and_only_saves_verified(fixture, monkeypatch, outcome):
    action = fixture
    launched = []
    learned = []
    tickets = []
    reports = []
    key = "a" * 64

    class Gate(action.InputGate):
        def __call__(self, event, _text):
            tickets.append(event)

    def launch(name, report):
        launched.append(name)
        if outcome == "verified":
            report("done", "Focused Spotify.")
        else:
            report("error", "Application launch cancelled.")

    def save(given_key, target):
        learned.append((given_key, target))
        return True

    monkeypatch.setattr(action, "_visible_app_launch", launch)
    monkeypatch.setattr(action.speech_names, "remember", save)
    monkeypatch.setattr(action.local_actions, "launch_app", lambda *_: pytest.fail("Unexpected direct launch"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("Unexpected planner handoff"))
    control = None if outcome == "no_gate" else Gate(None, None, enabled=True)
    action.dispatch(
        "No, I meant Spotify.",
        lambda *event: reports.append(event),
        voice=True,
        correction_key=key,
        control=control,
    )
    assert launched == ([] if outcome == "no_gate" else ["spotify"])
    assert learned == ([(key, "spotify")] if outcome == "verified" else [])
    assert tickets == ([] if outcome == "no_gate" else ["input_begin", "input_end"])
    assert reports[-1][0] == ("done" if outcome == "verified" else "error")
