"""Mocked checks for the broader desktop session router."""

import importlib.util
from pathlib import Path

import pytest

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"


def load(name):
    spec = importlib.util.spec_from_file_location("desktop_session_" + name, VOICE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hosted = load("hosted")
local = load("local_actions")
action = load("action")


@pytest.mark.parametrize(
    "text,expected",
    [
        ("What am I looking at?", ("screen", "")),
        ("Read this screen", ("screen", "")),
        ("Make the selected heading bold in LibreOffice", ("action", "LibreOffice")),
        ("Find the song on Spotify", ("action", "Spotify")),
        ("Open Firefox and click reload", ("open_action", "Firefox")),
        ("How do I make a chart in LibreOffice?", ("text", "")),
        ("In Python, how do I make a chart?", ("text", "")),
        ("In Python how do I make a chart?", ("text", "")),
        ("Click on the first video", ("action", "current app")),
        ("Click on the first video in Firefox", ("action", "Firefox")),
        ("Click on the search button on Spotify", ("action", "Spotify")),
    ],
)
def test_desktop_route(text, expected):
    assert hosted.route(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "Open Firefox and click purchase",
        "Open Terminal and press Enter",
        "Run an arbitrary shell command",
        "In Firefox, approve the payment",
    ],
)
def test_blocked_routes(text):
    with pytest.raises(hosted.RequestError):
        hosted.route(text)


def test_open_action_requires_matching_active_target(monkeypatch):
    calls = []
    monkeypatch.setattr(hosted.local_actions, "launch_app", lambda name: calls.append(name) or "Opened Firefox.")
    monkeypatch.setattr(
        hosted.local_actions,
        "focus_app",
        lambda name: calls.append(("focus", name)) or hosted.local_actions.MissingFocus(name),
    )
    monkeypatch.setattr(hosted.time, "sleep", lambda _: None)

    def target(name):
        calls.append(("verify", name))
        if calls.count(("verify", name)) < 3:
            raise hosted.RequestError("Still opening")
        return 123, "0xabc"

    monkeypatch.setattr(hosted, "semantic_target", target)
    assert hosted.activate_target("Firefox", allow_launch=True) == (123, "0xabc")
    assert calls == [
        ("verify", "Firefox"),
        ("focus", "Firefox"),
        "firefox",
        ("verify", "Firefox"),
        ("verify", "Firefox"),
    ]


def test_user_desktop_metadata_permissions(tmp_path):
    entry = tmp_path / "my-app.desktop"
    entry.write_text("[Desktop Entry]\nName=My App\n")
    assert local.safe_desktop_file(entry)
    entry.chmod(0o666)
    assert not local.safe_desktop_file(entry)


def test_spotify_before_hosted_and_point_click_before_fallback(monkeypatch):
    events = []
    monkeypatch.setattr(action.dictation, "insert", lambda text: None)
    monkeypatch.setattr(action.point, "matches", lambda text: False)
    monkeypatch.setattr(action.calculator, "calculate", lambda text: None)
    monkeypatch.setattr(action.spotify, "perform", lambda text, report: text == "Play Spotify")
    monkeypatch.setattr(action.youtube, "perform", lambda *args: False)
    monkeypatch.setattr(action.local_actions, "perform", lambda text: None)
    monkeypatch.setattr(action.point, "click", lambda text, report: events.append(text) or True)
    monkeypatch.setattr(action, "hosted", lambda *args: pytest.fail("Unexpected hosted fallback"))
    action.dispatch("Play Spotify")
    assert events == []
    action.dispatch("Click the play button")
    assert events == ["Click the play button"]


def test_aliases_require_full_class():
    assert hosted.app_matches("Spotify", ["com.spotify.Client"])
    assert not hosted.app_matches("Spotify", ["org.foo.Client"])
    assert not hosted.app_matches("Spotify", ["client"])
    assert hosted.app_matches("VS Code", ["com.microsoft.VSCode"])


def test_compound_unknown_app_is_rejected_before_first_action():
    assert action.compound_commands("set volume to 40 percent and then open unknown app") == []


def test_missing_desktop_executable_is_not_launched():
    class App:
        def should_show(self):
            return True

        def get_boolean(self, _):
            return False

        def get_executable(self):
            return None

    assert not local.visible(App())


def test_broken_desktop_entries_do_not_hide_valid_app(monkeypatch, tmp_path):
    for name in ("a-stale.desktop", "b-invalid.desktop", "c-broken-name.desktop", "z-editor.desktop"):
        (tmp_path / name).touch()

    class App:
        def __init__(self, name):
            self.name = name

        def should_show(self):
            return True

        def get_boolean(self, _):
            return False

        def get_name(self):
            if self.name == "error":
                raise ValueError("Broken metadata")
            return self.name

        def launch(self, files, context):
            assert files == []
            assert self.name == "Special Editor"
            return True

    class Api:
        class DesktopAppInfo:
            @staticmethod
            def new_from_filename(filename):
                name = Path(filename).name
                if name == "a-stale.desktop":
                    raise TypeError("constructor returned NULL")
                if name == "b-invalid.desktop":
                    return App(None)
                if name == "c-broken-name.desktop":
                    return App("error")
                return App("Special Editor")

    monkeypatch.setattr(local, "APP_DIRS", (tmp_path,))
    monkeypatch.setattr(local, "gio", lambda: Api)
    assert local._launch_app("special editor") == "Opened Special Editor."


@pytest.mark.parametrize(
    "text",
    [
        "open Firefox and click reload and then type private text",
        "open Firefox and click reload and then dictate private text",
        "open Firefox and click reload then press Enter",
        "open Firefox and click reload, choose Settings",
        "click reload then type private text",
        "click reload. Type private text",
        "open Firefox and click reload; press Enter",
        "click reload, please dictate private text",
        "click reload and could you insert text private text",
        "open Firefox and click reload and please, type private text",
    ],
)
def test_sequences_are_rejected_before_side_effects_or_hosted_fallback(monkeypatch, text):
    def forbidden(*args):
        pytest.fail("Unexpected local or hosted action")

    monkeypatch.setattr(action.dictation, "insert", forbidden)
    monkeypatch.setattr(action.calculator, "calculate", forbidden)
    monkeypatch.setattr(action.spotify, "perform", forbidden)
    monkeypatch.setattr(action.youtube, "perform", forbidden)
    monkeypatch.setattr(action.local_actions, "perform", forbidden)
    monkeypatch.setattr(action, "hosted", forbidden)
    messages = []
    action.dispatch(text, lambda *args: messages.append(args))
    assert len(messages) == 1
    assert messages[0][0] == "error"
    assert "private text" not in repr(messages)
    with pytest.raises(hosted.RequestError) as error:
        hosted.route(text)
    assert "private text" not in str(error.value)


def test_single_named_open_action_is_permitted(monkeypatch):
    monkeypatch.setattr(action.dictation, "insert", lambda text: None)
    monkeypatch.setattr(action.point, "matches", lambda text: False)
    monkeypatch.setattr(action.calculator, "calculate", lambda text: None)
    monkeypatch.setattr(action.spotify, "perform", lambda *args: False)
    monkeypatch.setattr(action.youtube, "perform", lambda *args: False)
    requests = []
    monkeypatch.setattr(action, "hosted", lambda text, report: requests.append(text))
    action.dispatch("Open Firefox and click reload")
    assert requests == ["Open Firefox and click reload"]
