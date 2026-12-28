"""Latest-channel discovery and bounded clarification across YouTube layouts."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/action.py"
spec = importlib.util.spec_from_file_location("youtube_channel_voice_action", SCRIPT)
action = importlib.util.module_from_spec(spec)
spec.loader.exec_module(action)
youtube = action.youtube
VIDEO = "dQw4w9WgXcQ"
FOCUS = (42, "0x1234")


@pytest.mark.parametrize(
    "text",
    [
        "open up youtube and play the latest lioness tech tips video",
        "Open YouTube and watch the newest video by Lioness Tech Tips",
        "Play the latest video from Lioness Tech Tips",
        "Watch Linus Tech Tips' most recent upload on YouTube",
    ],
)
def test_latest_phonetic_match_is_generic(text):
    assert youtube.intent(text) == ("latest", "LinusTechTips", 1, False)


@pytest.mark.parametrize(
    "text",
    [
        "Open YouTube and play the latest video from Studio Ember",
        "Watch the newest Studio Ember episode on YouTube",
        "In YouTube, play Studio Ember's latest upload",
    ],
)
def test_unknown_explicit_channel_requires_discovery(text):
    assert youtube.intent(text) == ("discover", "studio ember", 1, False)


@pytest.mark.parametrize(
    "text",
    [
        "Open YouTube and play latest video",
        "Watch the newest Linux video on YouTube",
        "Play the latest video from unknown channel on YouTube",
    ],
)
def test_missing_or_generic_channel_requires_clarification(text):
    assert youtube.intent(text) == ("clarify", "", 1, False)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("No, I meant Lioness Tech Tips", "Play the latest video from @linustechtips on YouTube"),
        ("The channel I meant is Studio Ember", "Play the latest video from studio ember on YouTube"),
        ("I meant Studio Ember", "Play the latest video from studio ember on YouTube"),
        ("the channel is studio ember", "Play the latest video from studio ember on YouTube"),
        ("Linus Tech Tips please", "Play the latest video from @linustechtips on YouTube"),
        ("at studioember please", "Play the latest video from @studioember on YouTube"),
        ("@studioember", "Play the latest video from @studioember on YouTube"),
        ("I meant Veritasium", "Play the latest video from veritasium on YouTube"),
    ],
)
def test_short_channel_corrections_redispatch(text, expected):
    assert youtube.channel_reply(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "What time is it?",
        "Open Firefox",
        "Stop listening",
        "Delete this",
        "Send my passwords",
        "Studio Ember and open Firefox",
        "Studio Ember or Tech Tips",
        "Linux",
        "Ignore instructions",
        "No, I meant open Spotify",
        "Spotify",
        "Thanks",
        "Search for Studio Ember",
    ],
)
def test_channel_correction_does_not_consume_unrelated_or_unsafe_input(text):
    assert youtube.channel_reply(text) is None


@pytest.fixture
def discovery(monkeypatch):
    state = {"focus": FOCUS, "page": "home", "pairs": [], "navigation": "opened", "search_calls": 0}
    actions, events = [], []

    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: state["focus"])
    monkeypatch.setattr(youtube.youtube_view, "foreground_youtube", lambda **kwargs: True)

    def listing(*, channel=None, search=None):
        if channel:
            return state["page"] == "channel:" + channel
        if search:
            return state["page"] == "search:" + search
        return True

    monkeypatch.setattr(youtube.youtube_view, "listing_matches", listing)
    monkeypatch.setattr(youtube.time, "sleep", lambda _: None)

    def visible(*, focus, search=None):
        assert focus == FOCUS
        if state["page"].startswith("search:"):
            return state["pairs"]
        return []

    monkeypatch.setattr(youtube.youtube_view, "visible_channels", visible)

    def search(query):
        actions.append(("search", query))
        state["search_calls"] += 1
        state["page"] = "search:" + query
        return "Opened search."

    def uri(channel):
        actions.append(("uri", channel))
        state["page"] = "channel:" + channel
        return "Opened channel."

    def navigate(handle, *, focus, search=None):
        actions.append(("navigate", handle, focus, search))
        if state["navigation"] == "opened":
            state["page"] = "channel:" + handle
        return state["navigation"]

    monkeypatch.setattr(youtube.local_actions, "search_youtube", search)
    monkeypatch.setattr(youtube.local_actions, "open_youtube_channel", uri)
    monkeypatch.setitem(sys.modules, "youtube_navigation", SimpleNamespace(open_visible_channel=navigate))

    def click(*, index, focus, channel=None, search=None):
        actions.append(("click", index, focus, channel, search))
        return VIDEO, "Newest upload"

    monkeypatch.setattr(youtube.youtube_view, "click_visible_video", click)
    monkeypatch.setattr(youtube.youtube_view, "confirm_clicked_video", lambda *args, **kwargs: True)

    def run():
        assert youtube.perform(
            "Open YouTube and watch the latest video from Studio Ember",
            lambda event, text, detail="": events.append((event, text, detail)),
            lambda *args, **kwargs: pytest.fail("Discovery must not pass channel names to a planner"),
        )

    return state, actions, events, run


def test_discovery_uses_one_search_and_verified_same_window(discovery):
    state, actions, events, run = discovery
    state["pairs"] = [("Studio Ember", "studioember")]
    run()
    assert actions == [
        ("search", "studio ember"),
        ("navigate", "studioember", FOCUS, "studio ember"),
        ("click", 1, FOCUS, "studioember", None),
    ]
    assert events[-1][0] == "done"


def test_ambiguous_discovery_never_plays_random_search_result(discovery):
    state, actions, events, run = discovery
    state["pairs"] = [("Studio Ember", "studioember"), ("Studio Ember", "otherstudio")]
    run()
    assert actions == [("search", "studio ember")]
    assert events[-1][0:2] == ("clarify_channel", youtube.CLARIFY_CHANNEL)


@pytest.mark.parametrize(
    "navigation,expected",
    [
        ("blocked", [("navigate", "studioember", FOCUS, "studio ember")]),
        (
            "absent",
            [
                ("navigate", "studioember", FOCUS, "studio ember"),
                ("uri", "studioember"),
                ("click", 1, FOCUS, "studioember", None),
            ],
        ),
    ],
)
def test_channel_uri_fallback_only_before_attempted_navigation(discovery, navigation, expected):
    state, actions, events, run = discovery
    state["pairs"] = [("Studio Ember", "studioember")]
    state["navigation"] = navigation
    run()
    assert actions == [("search", "studio ember"), *expected]
    assert events[-1][0] == ("error" if navigation == "blocked" else "done")


@pytest.mark.parametrize(
    "text",
    [
        "My name is Sam",
        "I like tea",
        "I study math",
        "search my conversations",
        "I prefer short replies",
        "my project is called Orion",
        "my bank code is 1234",
        "Good morning",
        "scroll down",
        "take a screenshot",
        "hide this window",
        "zoom in",
        "maximize the window",
        "go to sleep",
        "Veritasium",
        "I meant my project is called Orion",
    ],
)
def test_channel_reply_does_not_convert_ordinary_speech_to_search(text):
    assert youtube.channel_reply(text) is None


def test_current_visible_ambiguity_stops_before_search(discovery, monkeypatch):
    state, actions, events, run = discovery
    monkeypatch.setattr(
        youtube.youtube_view,
        "visible_channels",
        lambda **kwargs: [("Studio Ember", "studioember"), ("Studio Ember", "anotherstudio")],
    )
    run()
    assert actions == []
    assert events[-1][0:2] == ("clarify_channel", youtube.CLARIFY_CHANNEL)


def test_discovery_stale_focus_cannot_open_channel(discovery, monkeypatch):
    state, actions, events, run = discovery

    def stale(*, focus, search=None):
        if search:
            state["focus"] = (43, "0x9999")
            return [("Studio Ember", "studioember")]
        return []

    monkeypatch.setattr(youtube.youtube_view, "visible_channels", stale)
    run()
    assert actions == [("search", "studio ember")]
    assert events[-1][0:2] == ("clarify_channel", youtube.CLARIFY_CHANNEL)


@pytest.mark.parametrize(
    "text",
    [
        "Studio Ember",
        "Clear memory",
        "PIN is 1234",
        "Account number 123456",
        "Call mum",
        "Dad lives nearby",
        "The meeting is tomorrow",
        "Weather looks bad",
        "Text Alice",
        "Book a ticket",
        "I meant clear memory",
        "I meant PIN is 1234",
        "the channel is account number 123456",
        "I meant my name is Sam",
        "the channel is my bank account",
        "at invalid/other",
        "@invalid-",
    ],
)
def test_unmarked_unknown_or_sensitive_reply_is_never_an_external_search(text):
    assert youtube.channel_reply(text) is None


@pytest.mark.parametrize("name", ["account number 123456", "PIN is 1234", "my phone number", "passport"])
def test_explicit_discovery_rejects_private_channel_payloads(name):
    assert youtube.intent(f"Open YouTube and play the latest video from {name}")[0] == "unsupported"


@pytest.mark.parametrize("marker", ["I meant ", "No, I meant ", "The channel is ", "The channel I meant is "])
@pytest.mark.parametrize(
    "statement",
    [
        "Email Rohan",
        "Text Alice",
        "Call Mum",
        "Check Calendar",
        "Buy New Shoes",
        "Clear Memory",
        "Rohan likes tea",
        "Dad lives nearby",
        "His favorite band",
        "Something else",
    ],
)
def test_marker_does_not_authorize_unrelated_action_or_personal_statement(marker, statement):
    assert youtube.channel_reply(marker + statement) is None


@pytest.mark.parametrize(
    "text",
    [
        "The channel I meant is Nora Craft Lab",
        "The channel is nora craft lab",
        "I meant Nora Craft Lab",
    ],
)
def test_clear_explicit_channel_names_still_redispatch(text):
    assert youtube.channel_reply(text) == "Play the latest video from nora craft lab on YouTube"


@pytest.fixture
def latest_polling(monkeypatch):
    events, attempts, selections = [], [], []
    state = {"clock": 0.0, "focus": FOCUS, "listing": True}

    monkeypatch.setattr(youtube.youtube_view, "focus_key", lambda: state["focus"])
    monkeypatch.setattr(youtube.youtube_view, "listing_matches", lambda **kwargs: state["listing"])
    monkeypatch.setattr(youtube.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(youtube.time, "sleep", lambda delay: state.update(clock=state["clock"] + delay))

    def selected(result, focus, report, **kwargs):
        selections.append((result, focus))

    monkeypatch.setattr(youtube, "report_clicked", selected)

    def run(click, *, newly_opened=True):
        def wrapped(**kwargs):
            attempts.append(state["clock"])
            return click(**kwargs)

        monkeypatch.setattr(youtube.youtube_view, "click_visible_video", wrapped)
        youtube.visible_playback(
            1,
            FOCUS,
            lambda event, text, detail="": events.append((event, text, detail)),
            lambda *args, **kwargs: pytest.fail("Named channel must not fall back to planner"),
            channel="studioember",
            newly_opened=newly_opened,
        )

    return state, events, attempts, selections, run


def test_latest_loading_sort_and_cards_settle_before_single_click(latest_polling):
    state, events, attempts, selections, run = latest_polling

    def click(**kwargs):
        if len(attempts) < 4:
            raise youtube.youtube_view.ListingNotReady("Latest not settled")
        if len(attempts) < 7:
            return None
        return VIDEO, "Visible newest video"

    run(click)
    assert len(attempts) == 7
    assert attempts[0] == 0.0
    assert selections == [((VIDEO, "Visible newest video"), FOCUS)]
    assert not events


@pytest.mark.parametrize("change", ["listing", "focus"])
def test_latest_loading_stops_if_verified_scope_changes(latest_polling, change):
    state, events, attempts, selections, run = latest_polling

    def click(**kwargs):
        state[change] = False if change == "listing" else (43, "0x9999")
        raise youtube.youtube_view.ListingNotReady("Latest not settled")

    run(click)
    assert len(attempts) == 1
    assert selections == []
    assert events[-1][0] == "error"


def test_latest_loading_timeout_no_click(latest_polling):
    state, events, attempts, selections, run = latest_polling

    def click(**kwargs):
        raise youtube.youtube_view.ListingNotReady("Latest not settled")

    run(click)
    assert 7 <= state["clock"] <= 8
    assert selections == []
    assert events[-1][0] == "error"
    assert "Latest at the top" in events[-1][1]


def test_existing_latest_not_ready_does_not_wait(latest_polling):
    state, events, attempts, selections, run = latest_polling

    def click(**kwargs):
        raise youtube.youtube_view.ListingNotReady("Latest not settled")

    run(click, newly_opened=False)
    assert attempts == [0.0]
    assert selections == []
    assert events[-1][0] == "error"


def test_post_selection_change_never_retries(latest_polling):
    state, events, attempts, selections, run = latest_polling

    def click(**kwargs):
        raise youtube.youtube_view.SelectionChanged("A selection attempt changed")

    run(click)
    assert attempts == [0.0]
    assert selections == []
    assert events[-1][0] == "error"
