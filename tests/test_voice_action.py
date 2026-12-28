"""Regression tests for voice dispatch, with no desktop or network access."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("voice_action", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)


@pytest.fixture
def dispatch(monkeypatch):
    calls = []
    messages = []

    def handler(name, answer=None):
        def handle(text):
            calls.append((name, text))
            return answer

        return handle

    monkeypatch.setattr(action.dictation, "insert", handler("dictation"))
    monkeypatch.setattr(action.calculator, "calculate", handler("calculator"))
    monkeypatch.setattr(action.local_actions, "perform", handler("local"))
    monkeypatch.setattr(action, "hosted", lambda text, report: calls.append(("hosted", text)))

    def report(kind, text, detail=""):
        messages.append((kind, text, detail))

    def run(text):
        action.dispatch(text, report)
        return calls, messages

    return run, handler


def test_local_calculator_stops_dispatch(dispatch, monkeypatch):
    run, handler = dispatch
    monkeypatch.setattr(action.calculator, "calculate", handler("calculator", "2 + 3 = 5"))
    calls, messages = run("Open calculator and add 2 plus 3")
    assert [c[0] for c in calls] == ["calculator"]
    assert messages == [("done", "2 + 3 = 5", "")]


def test_failed_dictation_never_forwarded(dispatch, monkeypatch):
    run, handler = dispatch
    monkeypatch.setattr(action.dictation, "insert", handler("dictation", "Private text in diagnostic."))
    calls, messages = run("Please type This is private")
    assert calls == [("dictation", "dictate This is private")]
    assert messages == [("error", "Could not insert dictated text.", "")]


def test_local_failure_never_retried(dispatch, monkeypatch):
    run, handler = dispatch
    monkeypatch.setattr(action.local_actions, "perform", handler("local", "Could not open calculator."))
    calls, messages = run("Open calculator")
    assert [c[0] for c in calls] == ["calculator", "local"]
    assert messages == [("error", "Could not open calculator.", "")]


def test_invalid_local_raises_no_forward(dispatch, monkeypatch):
    run, _ = dispatch
    attempted = []

    def broken(text):
        attempted.append(text)
        raise RuntimeError("private detail")

    monkeypatch.setattr(action.calculator, "calculate", broken)
    calls, messages = run("add 2 plus 3")
    assert attempted == ["add 2 plus 3"]
    assert not calls
    assert messages[0][0] == "error"
    assert "private detail" not in repr(messages)


@pytest.mark.parametrize("command", ["delete all files", "send a message", "enter my password"])
def test_risky_requests_never_forwarded(dispatch, command):
    run, _ = dispatch
    calls, messages = run(command)
    assert not calls
    assert messages[0][0] == "error"


@pytest.mark.parametrize("command", ["", None, "a" * 4001, "type hello\nworld", "dictate"])
def test_invalid_command(dispatch, command):
    run, _ = dispatch
    calls, messages = run(command)
    assert not calls
    assert messages[0][0] == "error"


def test_unknown_routes_to_hosted(dispatch):
    run, _ = dispatch
    command = "tell me about Mars"
    calls, _ = run(command)
    assert [c[0] for c in calls] == ["calculator", "local", "hosted"]
    assert calls[-1][1] == command


@pytest.mark.parametrize(
    "command,payload",
    [
        ("type: Private text.", "Private text."),
        ("Type, Private text.", "Private text."),
        ("Dictate: Private text.", "Private text."),
        ("please, type this: Private text.", "Private text."),
        ("could you please type Private text.", "Private text."),
        ("Please—dictate: Private: text.", "Private: text."),
        ("type—Private text.", "Private text."),
        ("insert text: Private text.", "Private text."),
    ],
)
def test_punctuated_dictation_never_forwarded(dispatch, monkeypatch, command, payload):
    run, handler = dispatch
    monkeypatch.setattr(action.dictation, "insert", handler("dictation", "Text inserted."))
    calls, messages = run(command)
    assert calls == [("dictation", "dictate " + payload)]
    assert messages == [("done", "Text inserted.", "")]


@pytest.mark.parametrize("command", ["Type:", "please, dictate.", "could you please type this:"])
def test_empty_dictation_never_forwarded(dispatch, command):
    run, _ = dispatch
    calls, messages = run(command)
    assert not calls
    assert messages[0][0] == "error"


def test_punctuated_unrecognized_local_only(dispatch):
    run, _ = dispatch  # Simulate a failed or mismatched dictation handler.
    calls, messages = run("type: Confidential text")
    assert calls == [("dictation", "dictate Confidential text")]
    assert messages[0][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "point to the save button",
        "highlight save",
        "where is the save button",
    ],
)
def test_pointing_stays_local(dispatch, monkeypatch, command):
    run, handler = dispatch
    monkeypatch.setattr(action.point, "matches", lambda _: True)
    monkeypatch.setattr(action.point, "show", handler("point", "Highlighted the matching control."))
    calls, messages = run(command)
    assert calls == [("point", command)]
    assert messages[-1] == ("done", "Highlighted the matching control.", "")


@pytest.mark.parametrize(
    ("command", "instruction"),
    [
        ("circle save", {"op": "shape", "shape": "circle", "color": "blue"}),
        ("show me where the save button is", {"op": "outline"}),
    ],
)
def test_explicit_annotation_is_emitted_once(monkeypatch, command, instruction):
    anchor = {"rect": [12, 34, 40, 28], "pid": 123}
    monkeypatch.setattr(action.point, "locate", lambda _: anchor)
    monkeypatch.setattr(action.point, "show", lambda _: pytest.fail("annotation drew twice"))
    monkeypatch.setattr(action.dictation, "insert", lambda _: pytest.fail("annotation attempted dictation"))
    monkeypatch.setattr(action, "hosted", lambda *_: pytest.fail("local annotation went to the planner"))
    events = []
    action.dispatch(command, lambda *args, **metadata: events.append((args, metadata)))
    assert events == [(("ink", ""), {"instruction": {**instruction, "anchor": anchor}})]


def test_missing_point_target_never_forwarded(dispatch, monkeypatch):
    run, handler = dispatch
    monkeypatch.setattr(action.point, "matches", lambda _: True)
    monkeypatch.setattr(action.point, "show", handler("point", "Could not highlight that control."))
    calls, messages = run("highlight")
    assert [c[0] for c in calls] == ["point"]
    assert messages[-1][0] == "error"


@pytest.mark.parametrize(
    "command,parts",
    [
        ("Open Calculator and then open Files", ["open calculator", "open files"]),
        ("Open Calculator, and then open Files.", ["open calculator", "open files"]),
        ("Open Calculator, then open Files.", ["open calculator", "open files"]),
        ("set volume to 40 percent and open Firefox", ["set volume to 40 percent", "open firefox"]),
        ("open calculator and open Firefox and open Files", ["open calculator", "open firefox", "open files"]),
    ],
)
def test_complete_local_sequence(dispatch, monkeypatch, command, parts):
    run, handler = dispatch
    monkeypatch.setattr(action.local_actions, "perform", handler("local", "Completed."))
    calls, messages = run(command)
    assert [value for name, value in calls if name == "local"] == parts
    assert messages[-1] == ("done", " ".join(["Completed."] * len(parts)), "")


@pytest.mark.parametrize(
    "command",
    [
        "open calculator and then type private text",
        "mute speakers and then type private text",
        "open calculator and share my data",
        "set volume to 40 percent and then open unknown app",
        "open calculator and set volume to 999 percent",
        "open calculator and open Firefox and open Files and open Spotify and open editor and open settings",
        "open calculator and share my data and open Files",
        "open calculator and set volume to 40 percent and erase a document",
    ],
)
def test_unsupported_sequence_never_partially_executed(dispatch, command):
    run, _ = dispatch
    calls, messages = run(command)
    expected = [] if "type private text" in command else ["calculator"]
    assert [name for name, _ in calls] == expected
    assert messages[-1][0] == "error"


def test_sequence_stops_after_first_runtime_failure(dispatch, monkeypatch):
    run, handler = dispatch
    monkeypatch.setattr(action.local_actions, "perform", handler("local", "Could not open calculator."))
    calls, messages = run("Open calculator and then open files")
    assert [value for name, value in calls if name == "local"] == ["open calculator"]
    assert messages[-1] == ("error", "Could not open calculator.", "The second action was skipped.")


@pytest.mark.parametrize(
    "command",
    [
        "open my browser and search for Linux",
        "Open the web browser and search for Fedora and Hyprland.",
    ],
)
def test_browser_search_is_one_local_action(dispatch, monkeypatch, command):
    run, handler = dispatch
    monkeypatch.setattr(action.local_actions, "perform", handler("local", "Opened your web search."))
    calls, messages = run(command)
    assert [value for name, value in calls if name == "local"] == [command]
    assert messages[-1] == ("done", "Opened your web search.", "")


def test_browser_search_failure_never_forwarded(dispatch):
    run, _ = dispatch
    calls, messages = run("open my browser and search for Linux")
    assert [name for name, _ in calls] == ["calculator", "local"]
    assert messages[-1][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "Open my browser and search for Linux and then type private text",
        "Open my browser and search for Linux and then open Files",
    ],
)
def test_browser_search_rejects_additional_sequence(dispatch, command):
    run, _ = dispatch
    calls, messages = run(command)
    expected = [] if "type private text" in command else ["calculator"]
    assert [name for name, _ in calls] == expected
    assert messages[-1][0] == "error"
