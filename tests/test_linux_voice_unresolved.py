"""Exercise navigation fallback after definite local application lookup misses."""

import importlib.util
import io
import json
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("unresolved_action", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def calls(monkeypatch):
    monkeypatch.setattr(action.dictation, "insert", lambda _: None)
    monkeypatch.setattr(action.calculator, "calculate", lambda _: None)
    monkeypatch.setattr(action.point, "matches", lambda _: False)
    monkeypatch.setattr(action.point, "click", lambda *_: False)
    monkeypatch.setattr(action.spotify, "perform", lambda *_: False)
    monkeypatch.setattr(action.playlists, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.media, "perform", lambda *_, **__: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *_: False)
    monkeypatch.setattr(action.speech_names, "recall", lambda _: "")
    monkeypatch.setattr(action.speech_names, "target_for", lambda _: "")
    hosted = []
    events = []

    def host(text, callback, **metadata):
        hosted.append((text, metadata))
        callback("done", "Opened the requested control.")

    monkeypatch.setattr(action, "hosted", host)
    return hosted, events


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("open the sharing panel", action.local_actions.MissingApp("sharing panel")),
        ("open the upper right drawer", action.local_actions.MissingApp("upper right drawer")),
        ("bring up the available filters", action.local_actions.MissingFocus("available filters")),
        ("switch to the compact layout", action.local_actions.MissingFocus("compact layout")),
    ],
)
def test_navigation_miss_is_sent_to_visual_planner(monkeypatch, calls, text, answer):
    hosted, events = calls
    monkeypatch.setattr(action.local_actions, "perform", lambda _: answer)
    action.dispatch(text, lambda *args, **kwargs: events.append((args, kwargs)), screen_context=True)
    assert hosted == [(text, {"screen_context": True, "unresolved_navigation": True})]
    assert events == [(("done", "Opened the requested control.", ""), {})]


@pytest.mark.parametrize(
    ("text", "answer"),
    [
        ("open foobar", action.local_actions.MissingApp("foobar")),
        ("open sharing panel app", action.local_actions.MissingApp("sharing panel")),
        ("open the password manager", action.local_actions.MissingApp("password manager")),
        ("open the installed application", action.local_actions.MissingApp("installed application")),
        ("open the sharing panel", "More than one app matches that name. Please use the full app name."),
        ("open the sharing panel", "Could not open that app. Check that it is installed."),
        ("switch to the compact layout", "Could not verify that the requested application became active."),
        (
            "switch to the compact layout",
            "Could not find a unique running application. Focus it yourself and ask again.",
        ),
        ("open /home/user/private/file.txt", None),
    ],
)
def test_navigation_protects_local_failures_and_sensitive_requests(monkeypatch, calls, text, answer):
    hosted, events = calls
    monkeypatch.setattr(action.local_actions, "perform", lambda _: answer)
    action.dispatch(text, lambda *args, **kwargs: events.append((args, kwargs)))
    assert not hosted
    assert len(events) == 1
    assert events[0][0][0] == "error"


def test_declined_navigation_preserves_unknown_app_correction(monkeypatch, calls):
    _, events = calls
    answer = action.local_actions.MissingApp("sharing panel")
    monkeypatch.setattr(action.local_actions, "perform", lambda _: answer)

    def decline(_text, callback, **metadata):
        assert metadata == {"unresolved_navigation": True}
        callback("error", "No safe action", unresolved_navigation_declined=True)

    monkeypatch.setattr(action, "hosted", decline)
    action.dispatch("open the sharing panel", lambda *args, **kwargs: events.append((args, kwargs)))
    assert len(events) == 1
    assert events[0][0][1] == answer
    assert events[0][1]["unknown_app_key"] == action.speech_names.key_for("sharing panel")


def test_failed_visual_action_is_reported_once(monkeypatch, calls):
    _, events = calls
    monkeypatch.setattr(action.local_actions, "perform", lambda _: action.local_actions.MissingApp("sharing panel"))
    monkeypatch.setattr(
        action, "hosted", lambda _text, callback, **_: callback("error", "Could not click the control.")
    )
    action.dispatch("open the sharing panel", lambda *args, **kwargs: events.append((args, kwargs)))
    assert events == [(("error", "Could not click the control.", ""), {})]


def test_local_only_navigation_miss_does_not_reach_hosted(monkeypatch, calls):
    hosted, events = calls
    monkeypatch.setattr(action.local_actions, "perform", lambda _: action.local_actions.MissingApp("sharing panel"))
    action.dispatch("open the sharing panel", lambda *args, **kwargs: events.append((args, kwargs)), _local_only=True)
    assert not hosted
    assert len(events) == 1
    assert events[0][0][0] == "error"


def test_external_input_cannot_set_unresolved_navigation(monkeypatch):
    calls = []
    monkeypatch.setattr(action, "dispatch", lambda text, **context: calls.append((text, context)))
    monkeypatch.setattr(
        action.sys, "stdin", io.StringIO(json.dumps({"text": "open the sharing panel", "unresolved_navigation": True}))
    )
    action.main()
    assert calls == [("open the sharing panel", {"preferred": "", "screen_context": False})]


@pytest.mark.parametrize("value", ["true", 1, None])
def test_unresolved_navigation_metadata_must_be_boolean(monkeypatch, value):
    events = []
    monkeypatch.setattr(action.subprocess, "Popen", lambda *_, **__: pytest.fail("Unexpected hosted subprocess"))
    action.hosted("open the sharing panel", lambda *args: events.append(args), unresolved_navigation=value)
    assert events == [("error", "Could not verify the requested interface action.")]


def test_unresolved_navigation_transport_keeps_decline_internal(monkeypatch):
    requests = []
    events = []

    class Input:
        def write(self, value):
            requests.append(json.loads(value))

        def close(self):
            pass

    class Process:
        def __init__(self):
            self.stdin = Input()
            self.stdout = io.StringIO(
                json.dumps({"event": "error", "text": "No safe action", "unresolved_navigation_declined": True}) + "\n"
            )

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def wait(self):
            return 0

    monkeypatch.setattr(action.subprocess, "Popen", lambda *_, **__: Process())
    action.hosted(
        "open the sharing panel",
        lambda *args, **kwargs: events.append((args, kwargs)),
        unresolved_navigation=True,
    )
    action.hosted("open the sharing panel", lambda *args, **kwargs: events.append((args, kwargs)))
    assert requests == [
        {"text": "open the sharing panel", "unresolved_navigation": True},
        {"text": "open the sharing panel"},
    ]
    assert events == [
        (("error", "No safe action", ""), {"unresolved_navigation_declined": True}),
        (("error", "No safe action", ""), {}),
    ]
