"""One-use grounded references after a verified outline."""

from types import SimpleNamespace

import pytest
import test_voice_mixed_coordinator as mixed


coordinator = mixed.coordinator
bridge = mixed.bridge
voice = mixed.voice


@pytest.fixture
def pointing(bridge, monkeypatch):
    c, clock, settings, sent = bridge
    settings["reviewed_gestures"] = True
    monkeypatch.setattr(voice, "voice_screen_requested", lambda: True)
    return c, clock, settings, sent


def show_outline(c, at, *, acknowledged=True, outline=True, successful=True, typed=False):
    request = "Point to the Filters button"
    if typed:
        c.submit(request)
    else:
        c.listener_event({"event": "wake"})
        c.listener_event({"event": "command", "text": request})
    child = c.action

    def apply(_instruction):
        if not successful:
            raise ValueError
        return "Highlighted the matching control."

    c.ink = SimpleNamespace(apply=apply, hide=lambda: None, restore=lambda: None, clear=lambda: None)
    instruction = {
        "op": "outline" if outline else "shape",
        "anchor": {
            "pid": 164,
            "window": "0xabc",
            "outer": [0, 0, 800, 600],
            "rect": [40, 50, 60, 35],
            "monitor": 0,
            "workspace": 2,
            "title_hash": "a" * 64,
            "observed_at": at,
        },
    }
    c.on_event("action", child, {"event": "ink", "instruction": instruction})
    c.on_event("action", child, {"event": "exit"})
    if acknowledged and c.followup_token is not None:
        c.listener_event({"event": "armed", "token": c.followup_token, "continuous": True})


def click(c, *, typed=False, token=None, text="Click it.", speaker=None):
    if typed:
        c.typing_started()
        c.submit(text)
    else:
        voice_token = {"token": token} if token is not None else {}
        c.listener_event({"event": "wake", **voice_token})
        event = {"event": "command", "text": text, **voice_token}
        if speaker is not None:
            event["speaker"] = speaker
        c.listener_event(event)


@pytest.mark.parametrize("typed", [True, False])
def test_acknowledged_outline_passes_one_opaque_point_reference(pointing, typed):
    c, clock, _, sent = pointing
    show_outline(c, clock[0])
    assert c.session_point is not None and c.followup_confirmed
    reference = c.session_point[1]
    assert set(reference) == {"label", "fingerprint", "observed_at"}
    assert reference["label"] == "the filters button"
    assert len(reference["fingerprint"]) == 64
    # Other context fields cannot accompany a point click.
    c.session_player = "spotify"
    c.session_screen_context = True
    c.session_previous_command = "An unrelated command"
    click(c, typed=typed, token=c.followup_token)
    channel = "typed_continuation" if typed else "voice"
    assert sent[-1] == ("Click it.", {channel: True, "point_ref": reference})
    assert c.session_point is None and c.typed_followup is None
    if typed:
        assert not c.action_can_follow and c.followup_token is None
    child = c.action
    c.on_event("action", child, {"event": "done", "text": "Completed"})
    c.on_event("action", child, {"event": "exit"})
    click(c, typed=True)
    assert "point_ref" not in sent[-1][1]


@pytest.mark.parametrize("condition", ["acknowledgement", "failed outline", "wrong mark", "typed source", "expired"])
def test_unverified_points_do_not_reach_typed_child(pointing, condition):
    c, clock, _, sent = pointing
    show_outline(
        c,
        clock[0],
        acknowledged=condition != "acknowledgement",
        outline=condition != "wrong mark",
        successful=condition != "failed outline",
        typed=condition == "typed source",
    )
    if condition == "expired":
        clock[0] += 16
    click(c, typed=True)
    assert sent[-1][0] == "Click it." and "point_ref" not in sent[-1][1]


@pytest.mark.parametrize("boundary", ["cancel", "revoked", "expiry", "private"])
def test_composer_cannot_extend_point_authority(pointing, monkeypatch, boundary):
    c, clock, _, sent = pointing
    show_outline(c, clock[0])
    c.typing_started()
    assert c.typed_followup is not None
    if boundary == "cancel":
        c.overlay.on_typing_cancel()
    if boundary == "revoked":
        monkeypatch.setattr(voice, "voice_screen_requested", lambda: False)
    if boundary == "expiry":
        clock[0] += 15
    c.submit("Type click it" if boundary == "private" else "Click it.")
    assert "point_ref" not in sent[-1][1] and c.typed_followup is None


def test_guest_cannot_inherit_owners_point(pointing):
    c, clock, _, sent = pointing
    show_outline(c, clock[0])
    click(c, token=c.followup_token, speaker="guest")
    assert len(sent) == 1 and c.session_point is None
