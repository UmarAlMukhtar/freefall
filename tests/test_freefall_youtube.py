"""End-to-end voice routing tests with stubbed website and desktop access."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("youtube_voice_action", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)
youtube = action.youtube
VIDEO = "dQw4w9WgXcQ"


@pytest.fixture
def calls(monkeypatch):
    events = []
    invocations = []
    monkeypatch.setattr(action.dictation, "insert", lambda text: None)
    monkeypatch.setattr(youtube, "hyprland_session", lambda: False)
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda channel=None: True)
    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: (42, "0x1234"))
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: None)
    monkeypatch.setattr(youtube.time, "sleep", lambda _: None)
    monkeypatch.setattr(youtube.youtube_view, "listing_matches", lambda **kwargs: True)

    def click(*, index, focus, channel=None, search=None):
        invocations.append(("click", index, focus, channel, search))
        return VIDEO, "title"

    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", click)
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", lambda video_id, **kwargs: False)
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_navigation", lambda video_id, **kwargs: False)

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected video lookup, URI launch, or out-of-scope playback")

    import youtube_lookup

    monkeypatch.setattr(youtube_lookup, "latest", forbidden)
    monkeypatch.setattr(youtube_lookup, "search", forbidden)
    monkeypatch.setattr(youtube.youtube_view, "play_if_current", forbidden)
    monkeypatch.setattr(youtube.youtube_view, "ensure_playback", forbidden)
    monkeypatch.setattr(action.local_actions, "open_youtube_video", forbidden)
    monkeypatch.setattr(action.local_actions, "open_youtube_channel", forbidden)
    monkeypatch.setattr(action.local_actions, "search_youtube", forbidden)
    monkeypatch.setattr(action.local_actions, "open_site", forbidden)
    monkeypatch.setattr(action, "hosted", lambda text, report, **kwargs: invocations.append(("hosted", text, kwargs)))

    def run(text):
        action.dispatch(text, lambda kind, text, detail="": events.append((kind, text, detail)))
        return invocations, events

    return run


@pytest.mark.parametrize(
    "command",
    [
        "open YouTube and play latest Linux tech tips.",
        "Open YouTube. And play latest Linux tech tips.",
        "Open You Tube and play the latest from Linus Tech Tips",
        "Play the newest by the LTT on You Tube",
        "Play the most recent Linus Tech Tips upload",
        "Play the latest episode from the Linus Tech Tips",
        "Play latest LTT",
        "Play Linus Tech Tips’s latest",
        "Play Linus Tech Tips’ newest episode",
        "Play the newest Linus",
        "Open YouTube and play latest Linus video",
        "Open YouTube. Play the latest Linus video.",
        "Open YouTube, then play the latest video from Linus Tech Tips.",
        "Play the newest Linus Tech Tips video on YouTube",
        "Play the newest video from Linnestack Tips",
        "Play the latest video from Lina’s Tech Tips",
        "Play the latest video from Lina's Tech Tips",
        "Play the latest video on Linus Tech Tips",
        "Play latest video from Line us tech tips",
        "Play Linus’s latest video",
        "Play Linus Tech Tips latest video",
    ],
)
def test_latest(command, calls):
    actions, events = calls(command)
    assert actions == [("click", 1, (42, "0x1234"), "LinusTechTips", None)]
    assert events[-1] == (
        "error",
        "Requested playback of “title”.",
        "Playback could not be confirmed. Press Play in YouTube if needed.",
    )


@pytest.mark.parametrize(
    ("command", "index"),
    [
        ("play the first video", 1),
        ("play the second video", 2),
        ("play the 2nd one", 2),
        ("play the third video on my screen", 3),
        ("play the first one on YouTube", 1),
        ("click on the first video", 1),
        ("open the second video", 2),
        ("click the 3rd video on YouTube", 3),
    ],
)
def test_followup(command, index, calls):
    actions, events = calls(command)
    assert actions == [("click", index, (42, "0x1234"), None, None)]
    assert events[-1][0] == "error"


def test_search_and_play(calls):
    actions, events = calls("open YouTube and search for Linux tutorials and play the first video")
    assert actions == [("click", 1, (42, "0x1234"), None, "linux tutorials")]
    assert events[-1][0] == "error"


def test_hosted_only_in_verified_youtube(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    actions, _ = calls("play first video")
    assert actions == [
        (
            "hosted",
            "In YouTube, click the first visible full-length video card in the main video grid counting row by row excluding ads or Shorts",
            {"youtube_target": (42, "0x1234")},
        )
    ]


def test_no_youtube_context(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: False)
    actions, events = calls("play second video")
    assert not actions
    assert events[-1][0] == "error"


def test_scope_video_url_and_validation(monkeypatch):
    urls = []
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(action.local_actions, "_open_uri", lambda url, result: urls.append(url) or result)
    action.local_actions._open_youtube_video(VIDEO)
    action.local_actions._open_youtube_video("bad&autoplay=0")
    assert urls == [f"https://www.youtube.com/watch?v={VIDEO}&autoplay=1"]


def test_confirmed_new_playback(calls, monkeypatch):
    monkeypatch.setattr(
        youtube.youtube_view,
        "confirm_clicked_video",
        lambda video_id, focus, timeout, allow_resume: video_id == VIDEO and timeout == 10 and allow_resume,
    )
    actions, events = calls("open youtube and play latest Linux Tech Tips video")
    assert actions == [("click", 1, (42, "0x1234"), "LinusTechTips", None)]
    assert events[-2] == ("status", "Starting playback of “title”.", "")
    assert events[-1] == ("done", "Started playback of “title”.", "")


def test_open_youtube_before_ordinal(calls, monkeypatch):
    opened = []

    def browser(site):
        opened.append(site)
        return "Opened YouTube."

    monkeypatch.setattr(action.local_actions, "open_site", browser)
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: bool(opened))
    actions, events = calls("open YouTube and play the first video")
    assert opened == ["youtube"]
    assert actions == [("click", 1, (42, "0x1234"), None, None)]
    assert events[-1][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "Open YouTube and play the latest Linux video",
        "Open YouTube and play the latest Linux",
        "Play the most recent upload from Linux",
        "Play Linux’s newest episode",
    ],
)
def test_ambiguous_linux_video(command, calls):
    actions, events = calls(command)
    assert not actions
    assert events[-1] == (
        "error",
        youtube.CLARIFY_CHANNEL,
        youtube.CHANNEL_DETAIL,
    )


@pytest.mark.parametrize(
    "command", ["Open YouTube and watch something good", "Search YouTube for Linux and play something recent"]
)
def test_unsupported_media_request_is_local(command, calls):
    actions, events = calls(command)
    assert not actions
    assert events[-1][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "Open YouTube and play latest Linux tech tips and close the browser",
        "Open YouTube and play the newest Linus Tech Tips parody",
        "Open YouTube and play the most recent unknown channel",
    ],
)
def test_latest_requires_known_channel(command, calls):
    actions, events = calls(command)
    assert not actions
    assert events[-1][0] == "error"


def test_linux_tech_tips_search(calls):
    actions, _ = calls("Open YouTube and search for Linux tech tips and play the first video")
    assert actions == [("click", 1, (42, "0x1234"), None, "linux tech tips")]


def test_private_watch_launch(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    launches = []

    class Process:
        def poll(self):
            return None

    def popen(argv, **kwargs):
        launches.append((argv, kwargs))
        return Process()

    monkeypatch.setattr(action.local_actions.subprocess, "Popen", popen)
    monkeypatch.setattr(action.local_actions, "_open_uri", lambda *_: pytest.fail("default launch"))
    assert action.local_actions._open_youtube_video(VIDEO).startswith("Opened")
    argv, options = launches[0]
    profile = runtime / "freefall-youtube"
    assert profile.stat().st_mode & 0o777 == 0o700
    assert argv == [
        "/usr/bin/brave-browser",
        f"--user-data-dir={profile}",
        "--incognito",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--force-renderer-accessibility",
        f"https://www.youtube.com/watch?v={VIDEO}&autoplay=1",
    ]
    assert options == {
        "stdin": action.local_actions.subprocess.DEVNULL,
        "stdout": action.local_actions.subprocess.DEVNULL,
        "stderr": action.local_actions.subprocess.DEVNULL,
        "close_fds": True,
    }


@pytest.mark.parametrize(
    "unsafe",
    ["runtime_symlink", "runtime_shared", "profile_symlink", "profile_shared", "missing_browser", "launch_error"],
)
def test_watch_launch_fallback(tmp_path, monkeypatch, unsafe):
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    profile = runtime / "freefall-youtube"
    other = tmp_path / "other"
    other.mkdir(mode=0o700)
    if unsafe == "runtime_symlink":
        runtime = tmp_path / "link"
        runtime.symlink_to(other, target_is_directory=True)
    elif unsafe == "runtime_shared":
        runtime.chmod(0o755)
    elif unsafe == "profile_symlink":
        profile.symlink_to(other, target_is_directory=True)
    elif unsafe == "profile_shared":
        profile.mkdir(mode=0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    urls = []

    class FailedProcess:
        def poll(self):
            return 1

    def popen(*args, **kwargs):
        if unsafe == "missing_browser":
            raise FileNotFoundError
        if unsafe == "launch_error":
            return FailedProcess()
        pytest.fail("unsafe profile launch")

    monkeypatch.setattr(action.local_actions.subprocess, "Popen", popen)
    monkeypatch.setattr(action.local_actions, "_open_uri", lambda url, result: urls.append(url) or result)
    assert action.local_actions._open_youtube_video(VIDEO).startswith("Opened")
    assert urls == [f"https://www.youtube.com/watch?v={VIDEO}&autoplay=1"]


def test_attempted_click_unconfirmed_never_retries(calls, monkeypatch):
    confirmations = []

    def confirm(video_id, *, focus, timeout, allow_resume):
        confirmations.append((video_id, focus, timeout, allow_resume))
        return False

    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", confirm)
    actions, events = calls("Play the latest Linus video")
    assert actions == [("click", 1, (42, "0x1234"), "LinusTechTips", None)]
    assert confirmations == [(VIDEO, (42, "0x1234"), 10, True)]
    assert events[-1][0] == "error"


def test_attempted_click_confirmed_never_retries(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: True)
    actions, events = calls("Play the latest Linus video")
    assert actions == [("click", 1, (42, "0x1234"), "LinusTechTips", None)]
    assert events[-1] == ("done", "Started playback of “title”.", "")


def test_loading_accessibility_retries_before_hosted(calls, monkeypatch):
    accessible = iter([None, (VIDEO, "title")])
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: next(accessible))
    actions, events = calls("play the first video")
    assert not actions
    assert events[-1][1] == "Requested playback of “title”."


def test_transient_unavailable_document_retries(calls, monkeypatch):
    checks = 0

    def foreground():
        nonlocal checks
        checks += 1
        return checks >= 3

    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", foreground)
    actions, _ = calls("play the second video")
    assert actions == [("click", 2, (42, "0x1234"), None, None)]


def test_focus_change_during_discovery_prevents_action(calls, monkeypatch):
    focus = [42, "0x1234"]

    def visible(**kwargs):
        focus[:] = [43, "0x5678"]
        raise youtube.youtube_view.SelectionChanged

    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: tuple(focus))
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", visible)
    actions, events = calls("play the first video")
    assert not actions
    assert events[-1][0] == "error"
    assert "selection could not be confirmed" in events[-1][1]


@pytest.mark.parametrize("playing", [True, False])
def test_hosted_verifies_new_watch_without_resuming(calls, monkeypatch, playing):
    current = [None]
    confirmations = []

    def hosted(command, report, *, youtube_target):
        assert youtube_target == (42, "0x1234")
        assert "excluding ads or Shorts" in command
        current[0] = VIDEO
        report("done", "Clicked video.")

    def confirm(video_id, *, focus, timeout, allow_resume):
        confirmations.append((video_id, focus, timeout, allow_resume))
        return playing

    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: current[0])
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", confirm)
    monkeypatch.setattr(action, "hosted", hosted)
    actions, events = calls("play the first video")
    assert not actions
    assert confirmations == [(VIDEO, (42, "0x1234"), 10, False)]
    assert events[-1][0] == ("done" if playing else "error")
    if playing:
        assert "requested position" in events[-1][2]


def test_hosted_stale_watch_id_does_not_report_success(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(action, "hosted", lambda command, report, **kwargs: report("done", "Clicked video."))
    monkeypatch.setattr(
        youtube.youtube_view, "confirm_clicked_video", lambda *_args, **_kwargs: pytest.fail("Stale playback")
    )
    _, events = calls("play first video")
    assert events[-1][0] == "error"


def test_hosted_focus_change_does_not_verify_other_browser(calls, monkeypatch):
    focus = [(42, "0x1234")]

    def hosted(command, report, *, youtube_target):
        assert youtube_target == focus[0]
        focus[0] = (43, "0x5678")
        report("done", "Clicked video.")

    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: focus[0])
    monkeypatch.setattr(action, "hosted", hosted)
    monkeypatch.setattr(
        youtube.youtube_view, "confirm_clicked_video", lambda *_args, **_kwargs: pytest.fail("Different browser")
    )
    _, events = calls("play the first video")
    assert events[-1][0] == "error"


def test_non_hyprland_allows_exact_accessible_result(calls, monkeypatch):
    monkeypatch.setattr(youtube, "hyprland_session", lambda: False)
    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: None)
    actions, _ = calls("play second video")
    assert actions == [("click", 2, None, None, None)]


def test_non_hyprland_does_not_use_hosted_without_target(calls, monkeypatch):
    monkeypatch.setattr(youtube, "hyprland_session", lambda: False)
    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: None)
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    actions, events = calls("play second video")
    assert not actions
    assert events[-1][0] == "error"


@pytest.mark.parametrize("command", ["Play the first video", "Make it full screen in YouTube"])
def test_hyprland_title_only_never_authorizes_youtube_input(calls, monkeypatch, command):
    monkeypatch.setattr(youtube, "hyprland_session", lambda: True)
    monkeypatch.setattr(youtube.youtube_view, "page_key", lambda _focus: None)
    monkeypatch.setattr(youtube.youtube_view, "pending_tab_key", lambda _focus: None)
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(
        youtube.youtube_view, "set_player_view", lambda *_args, **_kwargs: pytest.fail("No accessible page binding")
    )
    actions, events = calls(command)
    assert actions == []
    assert events[-1][0] == "error"
    assert "active YouTube tab" in events[-1][1]


@pytest.mark.parametrize(
    ("command", "op", "name", "channel", "search"),
    [
        ("Play latest Linus video", "open_youtube_channel", "LinusTechTips", "LinusTechTips", None),
        (
            "Search YouTube for cats and play the second video",
            "search_youtube",
            "cats",
            None,
            "cats",
        ),
    ],
)
def test_opens_requested_listing_only_when_needed(calls, monkeypatch, command, op, name, channel, search):
    opened = []

    def open_listing(argument):
        opened.append(argument)
        return "Opened YouTube."

    def matches(**kwargs):
        assert kwargs == {"channel": channel, "search": search}
        return bool(opened)

    monkeypatch.setattr(action.local_actions, op, open_listing)
    monkeypatch.setattr(youtube.youtube_view, "listing_matches", matches)
    actions, _ = calls(command)
    assert opened == [name]
    assert actions == [("click", 1 if channel else 2, (42, "0x1234"), channel, search)]


def test_listing_mismatch_never_clicks(calls, monkeypatch):
    opened = []
    monkeypatch.setattr(action.local_actions, "search_youtube", lambda query: opened.append(query) or "Opened YouTube.")
    monkeypatch.setattr(youtube.youtube_view, "listing_matches", lambda **kwargs: False)
    actions, events = calls("Search YouTube for cats and play the second video")
    assert opened == ["cats"]
    assert not actions
    assert events[-1][0] == "error"


def test_ordinal_unsafe_compound_not_interpreted_as_search(calls):
    actions, events = calls("Open YouTube and play the first video and close the browser")
    assert not actions
    assert events[-1][0] == "error"


def test_hosted_no_known_starting_page_cannot_confirm_change(calls, monkeypatch):
    current = [None]
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    monkeypatch.setattr(youtube.youtube_view, "listing_matches", lambda **kwargs: False)
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: current[0])
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: True)

    def hosted(command, report, **kwargs):
        current[0] = VIDEO
        report("done", "Clicked video.")

    monkeypatch.setattr(action, "hosted", hosted)
    _, events = calls("play first video")
    assert events[-1] == (
        "error",
        "A YouTube video is playing.",
        "Could not independently confirm that the selection changed.",
    )


@pytest.mark.parametrize("command", ["click the first result", "click on the first one", "open the first one"])
def test_generic_ordinal_does_not_claim_other_app(calls, monkeypatch, command):
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: False)
    assert (
        youtube.perform(
            command,
            lambda *_: pytest.fail("YouTube claimed a generic ordinal outside YouTube"),
            lambda *_, **kwargs: pytest.fail("YouTube forwarded a generic ordinal outside YouTube"),
        )
        is False
    )


@pytest.mark.parametrize("command", ["click the first result", "open the first one"])
def test_generic_ordinal_uses_verified_youtube(calls, command):
    actions, _ = calls(command)
    assert actions == [("click", 1, (42, "0x1234"), None, None)]


@pytest.mark.parametrize(
    "command", ["click the first video", "click the first result on YouTube", "open the first one on YouTube"]
)
def test_explicit_video_or_youtube_without_focus_is_local_error(calls, monkeypatch, command):
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: False)
    actions, events = calls(command)
    assert not actions
    assert events[-1][0] == "error"


@pytest.mark.parametrize(
    ("command", "ordinal"),
    [
        ("Play latest Linus video", "first"),
        ("Search YouTube for cats and play the second video", "second"),
        ("Search YouTube for cats and play the third video", "third"),
    ],
)
def test_missing_named_listing_target_never_uses_hosted(calls, monkeypatch, command, ordinal):
    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    actions, events = calls(command)
    assert not actions
    assert events[-1] == (
        "error",
        "Could not identify the requested video in the YouTube listing.",
        f"Focus the requested listing and say “Click the {ordinal} video.”",
    )


@pytest.mark.parametrize(
    "command",
    [
        "Click the first video",
        "Click on the first video",
        "Open the first video",
        "Open YouTube and click the first video",
        "Search YouTube for cats and click the first video",
        "Search YouTube for cats and open the first video",
    ],
)
def test_click_or_open_confirms_navigation_without_play(calls, monkeypatch, command):
    confirmations = []

    def confirm(video_id, *, focus, timeout):
        confirmations.append((video_id, focus, timeout))
        return True

    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_navigation", confirm)
    monkeypatch.setattr(
        youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: pytest.fail("Unexpected playback action")
    )
    actions, events = calls(command)
    assert len(actions) == 1
    assert actions[0][0] == "click"
    assert confirmations == [(VIDEO, (42, "0x1234"), 10)]
    assert events[-1] == ("done", "Opened “title”.", "")


def test_click_navigation_failure_does_not_repeat_or_claim_success(calls, monkeypatch):
    monkeypatch.setattr(
        youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: pytest.fail("Unexpected playback action")
    )
    actions, events = calls("click first video")
    assert len(actions) == 1
    assert events[-1] == ("error", "Could not confirm that “title” opened.", "")


def test_hosted_click_confirms_navigation_without_play(calls, monkeypatch):
    current = [None]
    confirmations = []

    def hosted(command, report, *, youtube_target):
        assert youtube_target == (42, "0x1234")
        current[0] = VIDEO
        report("done", "Clicked video.")

    def confirm(video_id, *, focus, timeout):
        confirmations.append((video_id, focus, timeout))
        return True

    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", lambda **kwargs: None)
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: current[0])
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_navigation", confirm)
    monkeypatch.setattr(
        youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: pytest.fail("Unexpected playback action")
    )
    monkeypatch.setattr(action, "hosted", hosted)
    _, events = calls("click first video")
    assert confirmations == [(VIDEO, (42, "0x1234"), 10)]
    assert events[-1] == (
        "done",
        "Opened a YouTube video.",
        "Could not independently verify that it was the requested position.",
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("Make it full screen.", ("fullscreen", True)),
        ("Could you make it full screen?", ("fullscreen", True)),
        ("Make it full screen?", ("fullscreen", True)),
        ("Now, make the video full-screen please", ("fullscreen", True)),
        ("make this fullscreen", ("fullscreen", True)),
        ("Full screen", ("fullscreen", True)),
        ("enter full screen", ("fullscreen", True)),
        ("go fullscreen", ("fullscreen", True)),
        ("go into full screen", ("fullscreen", True)),
        ("switch to full screen mode", ("fullscreen", True)),
        ("put it in full screen", ("fullscreen", True)),
        ("exit full-screen", ("fullscreen", False)),
        ("go out of fullscreen", ("fullscreen", False)),
        ("leave full screen", ("fullscreen", False)),
        ("take it out of fullscreen", ("fullscreen", False)),
        ("click on exit full screen", ("fullscreen", False)),
        ("click the full screen button on YouTube", ("fullscreen", True)),
        ("In YouTube, make it full screen", ("fullscreen", True)),
        ("In the YouTube app, make it full screen", ("fullscreen", True)),
        ("make it full screen in the YouTube window", ("fullscreen", True)),
        ("make it full screen on YouTube application", ("fullscreen", True)),
        ("In You Tube: please make it full screen", ("fullscreen", True)),
        ("Make it full screen in YouTube", ("fullscreen", True)),
        ("Make it full screen on YouTube please", ("fullscreen", True)),
        ("theatre mode", ("theater", True)),
        ("switch to cinema mode", ("theater", True)),
        ("exit theater mode", ("theater", False)),
        ("click the default view button", ("theater", False)),
        ("normal view", ("theater", False)),
        ("go back to the normal view", ("theater", False)),
    ],
)
def test_player_view_request_phrasing(command, expected):
    assert youtube.player_view_request(command) == expected


@pytest.mark.parametrize(
    "command",
    [
        "Is it full screen?",
        "full screen?",
        "do not make it full screen",
        "make it not full screen",
        "make it full screen and close the browser",
        "make it full screen in VLC",
        "make the window full screen",
        "make the browser window full screen",
        "type make it full screen",
        "dictate fullscreen",
    ],
)
def test_player_view_request_ignores_ambiguous_or_non_player_actions(command):
    assert youtube.player_view_request(command) is None


@pytest.mark.parametrize("result", ["changed", "already", "blocked", "unconfirmed"])
def test_player_view_local_attempt_is_terminal(calls, monkeypatch, result):
    invoked = []

    def change(mode, enabled, *, focus, video_id):
        invoked.append((mode, enabled, focus, video_id))
        return result

    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", change)
    actions, events = calls("Could you make it full screen?")
    assert invoked == [("fullscreen", True, (42, "0x1234"), VIDEO)]
    assert not actions
    assert events[-1][0] == ("done" if result in {"changed", "already"} else "error")


def test_player_view_outside_youtube_is_not_claimed(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: False)
    assert (
        youtube.perform(
            "make it full screen",
            lambda *_: pytest.fail("YouTube claimed another window"),
            lambda *_, **kwargs: pytest.fail("YouTube forwarded another window"),
        )
        is False
    )


def test_player_view_requires_known_watch_id(calls, monkeypatch):
    monkeypatch.setattr(
        youtube.youtube_view, "set_player_view", lambda *_args, **_kwargs: pytest.fail("No verified video")
    )
    actions, events = calls("Make it full screen")
    assert not actions
    assert events[-1][0] == "error"


def test_player_view_unknown_state_does_not_use_hosted(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", lambda *args, **kwargs: "unavailable")
    monkeypatch.setattr(youtube.youtube_view, "player_view_state", lambda *args, **kwargs: None)
    actions, events = calls("Make it full screen")
    assert not actions
    assert events[-1][0] == "error"


@pytest.mark.parametrize(
    ("command", "mode", "desired", "button"),
    [
        ("Make it full screen", "fullscreen", True, "Full screen"),
        ("Exit fullscreen", "fullscreen", False, "Exit full screen"),
        ("Theater mode", "theater", True, "Theater mode"),
        ("Normal view", "theater", False, "Default view"),
    ],
)
def test_player_view_hosted_is_bound_and_independently_verified(calls, monkeypatch, command, mode, desired, button):
    state = [not desired]
    checks = []
    requests = []

    def read(actual_mode, *, focus, video_id):
        checks.append((actual_mode, focus, video_id))
        return state[0]

    def hosted(prompt, report, *, youtube_target, youtube_watch_id):
        requests.append((prompt, youtube_target, youtube_watch_id))
        state[0] = desired
        report("done", "Clicked button.")

    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", lambda *args, **kwargs: "unavailable")
    monkeypatch.setattr(youtube.youtube_view, "player_view_state", read)
    monkeypatch.setattr(action, "hosted", hosted)
    actions, events = calls(command)
    assert not actions
    assert requests == [(f"In YouTube, click the {button} button on the video player", (42, "0x1234"), VIDEO)]
    assert checks == [(mode, (42, "0x1234"), VIDEO)] * 2
    assert events[-1][0] == "done"


def test_player_view_hosted_different_watch_id_is_not_verified(calls, monkeypatch):
    watch_id = [VIDEO]
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: watch_id[0])
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", lambda *args, **kwargs: "unavailable")
    monkeypatch.setattr(youtube.youtube_view, "player_view_state", lambda *args, **kwargs: False)

    def hosted(prompt, report, **kwargs):
        watch_id[0] = "abcdefghijk"
        report("done", "Clicked button.")

    monkeypatch.setattr(action, "hosted", hosted)
    _, events = calls("Make it full screen")
    assert events[-1][0] == "error"


def test_player_view_already_desired_state_never_toggles(calls, monkeypatch):
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", lambda *args, **kwargs: "unavailable")
    monkeypatch.setattr(youtube.youtube_view, "player_view_state", lambda *args, **kwargs: True)
    actions, events = calls("Make it full screen")
    assert not actions
    assert events[-1] == ("done", "YouTube is already in full screen.", "")


def test_player_view_watch_changes_before_attempt(calls, monkeypatch):
    watch_ids = iter([VIDEO, "abcdefghijk"])
    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: next(watch_ids))
    monkeypatch.setattr(
        youtube.youtube_view, "set_player_view", lambda *args, **kwargs: pytest.fail("Watch target changed")
    )
    actions, events = calls("Make it full screen")
    assert not actions
    assert events[-1][0] == "error"


@pytest.mark.parametrize(
    "command",
    [
        "In YouTube, make it full screen",
        "In the YouTube app, make it full screen",
        "Make it full screen in YouTube",
        "Make it full screen on YouTube please",
    ],
)
def test_explicit_player_view_requires_verified_youtube_target(calls, monkeypatch, command):
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda: False)
    actions, events = calls(command)
    assert not actions
    assert events[-1] == ("error", "Focus the YouTube video and try again.", "")


@pytest.mark.parametrize(
    "command", ["In YouTube, make it full screen", "Make it full screen in YouTube", "Make it full screen on YouTube"]
)
def test_explicit_player_view_uses_bound_local_action(calls, monkeypatch, command):
    invoked = []

    def set_view(mode, enabled, *, focus, video_id):
        invoked.append((mode, enabled, focus, video_id))
        return "changed"

    monkeypatch.setattr(youtube.youtube_view, "current_watch_id", lambda: VIDEO)
    monkeypatch.setattr(youtube.youtube_view, "set_player_view", set_view)
    actions, events = calls(command)
    assert not actions
    assert invoked == [("fullscreen", True, (42, "0x1234"), VIDEO)]
    assert events[-1][0] == "done"
