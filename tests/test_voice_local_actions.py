"""Hermetic checks for the voice desktop-action router."""

import importlib.util
from pathlib import Path
import subprocess

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/local_actions.py"
spec = importlib.util.spec_from_file_location("local_actions", SCRIPT)
router = importlib.util.module_from_spec(spec)
spec.loader.exec_module(router)


@pytest.fixture
def calls(monkeypatch):
    observed = []

    def mock_run(argv, **kwargs):
        observed.append(argv)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(router.subprocess, "run", mock_run)
    return observed


def test_volume_commands_and_no_unqualified_media(calls):
    assert router.perform("Please set volume to forty-five percent.") == "Set volume to 45 percent."
    assert calls[-1] == ["/usr/bin/wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", "45%"]
    assert router.perform("Turn the volume down by twenty percent.")
    assert calls[-1][-1] == "20%-"
    assert router.perform("Unmute speakers.")
    assert calls[-1][-2:] == ["@DEFAULT_AUDIO_SINK@", "0"]
    count = len(calls)
    assert router.perform("Next song.") is None
    assert len(calls) == count


def test_invalid_values_and_unsupported_commands(calls):
    assert router.perform("Set volume to 120 percent")
    assert router.perform("Set brightness to zero")
    assert not calls
    for command in [
        "delete my files",
        "shutdown",
        "run rm -rf",
        "open /etc/passwd",
        "open calculator and add 2 plus 3",
        "send a message",
        "mute microphone",
    ]:
        assert router.perform(command) is None


def test_brightness_relative_respects_floor(monkeypatch, calls):
    monkeypatch.setattr(
        router.subprocess, "check_output", lambda argv, **kwargs: b"15" if argv[-1] == "get" else b"100"
    )
    assert router.perform("Lower brightness by thirty percent") == "Set brightness to 10 percent."
    assert calls[-1] == ["/usr/bin/brightnessctl", "set", "10%"]


def test_subprocess_failure_reports_failure(monkeypatch):
    monkeypatch.setattr(router.subprocess, "run", lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1))
    assert "did not respond" in router.perform("mute volume")


@pytest.fixture
def browser_openings(monkeypatch, tmp_path):
    desktop = tmp_path / "brave-browser.desktop"
    desktop.touch()
    openings = []

    class FakeBrowser:
        def get_name(self):
            return "Brave"

        def get_categories(self):
            return "Network;WebBrowser;"

        def get_boolean(self, name):
            assert name == "Terminal"
            return False

        def should_show(self):
            return True

        def launch_uris(self, uris, context):
            assert context is None
            assert len(uris) == 1
            openings.extend(uris)
            return True

    class Fake:
        class DesktopAppInfo:
            @staticmethod
            def new_from_filename(filename):
                assert filename == str(desktop)
                return FakeBrowser()

    def default_browser(argv, **kwargs):
        assert argv == ["/usr/bin/xdg-mime", "query", "default", "x-scheme-handler/https"]
        return "brave-browser.desktop\n"

    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    monkeypatch.setattr(router, "under_user_systemd", lambda: False)
    monkeypatch.setattr(router.subprocess, "check_output", default_browser)
    monkeypatch.setattr(router, "APP_DIRS", (tmp_path,))
    monkeypatch.setattr(router, "gio", lambda: Fake)
    return openings


def test_web_search_is_encoded(browser_openings):
    assert router.perform("search the web for fish & chips") == "Opened your web search."
    assert browser_openings == ["https://www.google.com/search?q=fish+%26+chips"]


def test_visible_trusted_app_launch(monkeypatch, tmp_path):
    desktop = tmp_path / "brave-browser.desktop"
    desktop.touch()

    class FakeApp:
        def should_show(self):
            return True

        def get_boolean(self, name):
            return False

        def get_name(self):
            return "Brave"

        def launch(self, files, context):
            assert files == []
            return True

    class FakeApi:
        class DesktopAppInfo:
            @staticmethod
            def new_from_filename(filename):
                assert filename == str(desktop)
                return FakeApp()

    monkeypatch.setattr(router, "APP_DIRS", (tmp_path,))
    monkeypatch.setattr(router, "gio", lambda: FakeApi)
    assert router.perform("Could you launch Brave please?") == "Opened Brave."


def test_scope_search_arguments_are_passed_on_stdin(monkeypatch):
    import json

    monkeypatch.setattr(router, "under_user_systemd", lambda: True)

    def run(argv, **kwargs):
        assert argv[0:5] == ["/usr/bin/systemd-run", "--user", "--scope", "--quiet", "--collect"]
        assert "fish & chips" not in " ".join(argv)
        assert json.loads(kwargs["input"]) == {"action": "search", "argument": "fish & chips"}
        assert kwargs["timeout"] == 10
        return subprocess.CompletedProcess(argv, 0, json.dumps("Opened your web search."))

    monkeypatch.setattr(router.subprocess, "run", run)
    assert router.perform("Search for fish & chips") == "Opened your web search."


@pytest.mark.parametrize(
    ("command", "uri"),
    [
        ("open youtube", "https://www.youtube.com/"),
        ("open gmail", "https://mail.google.com/"),
        ("open github", "https://github.com/"),
        ("open youtube music", "https://music.youtube.com/"),
        ("search youtube for lo-fi & jazz", "https://www.youtube.com/results?search_query=lo-fi+%26+jazz"),
        ("search for lo-fi & jazz on youtube", "https://www.youtube.com/results?search_query=lo-fi+%26+jazz"),
        ("search lo-fi & jazz on youtube", "https://www.youtube.com/results?search_query=lo-fi+%26+jazz"),
        ("open my browser and search for cats", "https://www.google.com/search?q=cats"),
    ],
)
def test_explicit_site_and_search_requests(browser_openings, command, uri):
    assert router.perform(command).startswith("Opened")
    assert browser_openings == [uri]
    assert router.perform("open youtube and play the first video") is None


def test_launch_entry_creates_media_metadata_only_on_success():
    class App:
        def __init__(self, success):
            self.success = success

        def launch(self, files, context):
            return self.success

    result = router._launch_entry("com.spotify.Client.desktop", "Spotify", App(True))
    assert result == "Opened Spotify."
    assert result.player == "spotify"
    failure = router._launch_entry("com.spotify.Client.desktop", "Spotify", App(False))
    assert not isinstance(failure, router.PlaybackTarget)
    unrelated = router._launch_entry("other.desktop", "Spotify", App(True))
    assert not isinstance(unrelated, router.PlaybackTarget)


def test_scoped_launch_preserves_successful_spotify_metadata(monkeypatch):
    import json

    def run(argv, **kwargs):
        assert json.loads(kwargs["input"]) == {"action": "app", "argument": "spotify"}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"text": "Opened Spotify.", "player": "spotify"}))

    monkeypatch.setattr(router.subprocess, "run", run)
    value = router.launch_in_scope("app", "spotify")
    assert isinstance(value, router.PlaybackTarget)
    assert value.player == "spotify"
