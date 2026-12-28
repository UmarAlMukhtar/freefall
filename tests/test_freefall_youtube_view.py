import importlib.util
from pathlib import Path
from types import SimpleNamespace

_SPEC = importlib.util.spec_from_file_location(
    "youtube_view",
    Path(__file__).parents[1] / "clients/linux/packaging/voice/youtube_view.py",
)
view = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(view)


def test_video_id_is_strictly_youtube():
    assert view._video_id("https://www.youtube.com/watch?v=abcdefghijk") == "abcdefghijk"
    for uri in (
        "https://youtube.com.evil.test/watch?v=abcdefghijk",
        "https://youtube.com@evil.test/watch?v=abcdefghijk",
        "https://www.youtube.com/playlist?list=abcdefghijk",
        "https://youtube.com/watch?v=abcdefghijk&v=12345678901",
        "https://youtube.com/watch?v=abcdefghijk&v=",
        "https://youtube.com/watch?v=too_short",
    ):
        assert view._video_id(uri) is None


class Node:
    def __init__(self, role, name="", uri="", children=(), visible=True, x=0, y=0, width=10, height=10):
        self.role = role
        self.name = name
        self.uri = uri
        self.children = children
        self.visible = visible
        self.x = x
        self.y = y
        self.width = width
        self.height = height

    def __iter__(self):
        return iter(self.children)

    def getState(self):
        return SimpleNamespace(contains=lambda state: self.visible)

    def getRoleName(self):
        return self.role

    def getAttributes(self):
        return []

    def queryComponent(self):
        return SimpleNamespace(
            getExtents=lambda coords: SimpleNamespace(x=self.x, y=self.y, width=self.width, height=self.height)
        )

    def queryHyperlink(self):
        return SimpleNamespace(getURI=lambda index: self.uri)


def test_visible_distinct_organic_links():
    def link(video_id, **kwargs):
        return Node("link", video_id, "https://youtube.com/watch?v=" + video_id, **kwargs)

    first = link("abcdefghijk")
    second = link("12345678901")
    document = Node(
        "document web",
        children=(
            Node("group", "Sponsored", children=(link("aaaaaaaaaaa"),)),
            link("bbbbbbbbbbb", visible=False),
            Node("complementary", children=(link("ccccccccccc"),)),
            link("ddddddddddd", x=100),
            first,
            first,
            second,
        ),
    )
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, DESKTOP_COORDS=3)
    assert view._videos(document, atspi, 1) == ("abcdefghijk", "abcdefghijk")
    assert view._videos(document, atspi, 2) == ("12345678901", "12345678901")
    assert view._videos(document, atspi, 3) is None


def test_hyprland_title_requires_browser_and_youtube_suffix(monkeypatch):
    import json

    response = {"class": "brave-browser", "title": "A video - YouTube - Brave"}
    monkeypatch.setattr(
        view.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(response)),
    )
    assert view._hyprland_youtube()
    response["class"] = "terminal"
    assert not view._hyprland_youtube()
    response.update({"class": "firefox", "title": "YouTube news — Mozilla Firefox"})
    assert not view._hyprland_youtube()


def test_ensure_playback_resumes_once(monkeypatch):
    calls = []
    states = iter(["Paused", "Resuming", "Paused", "Playing"])

    def status(video_id, *, resume):
        calls.append(resume)
        return next(states)

    monkeypatch.setattr(view, "_matching_playback", status)
    monkeypatch.setattr(view, "_watch_playback", lambda *args, **kwargs: None)
    monkeypatch.setattr(view.time, "sleep", lambda delay: None)
    assert view.ensure_playback("abcdefghijk")
    assert calls == [True, True, False, False]


def test_ensure_playback_leaves_playing_media_alone(monkeypatch):
    monkeypatch.setattr(view, "_matching_playback", lambda *args, **kwargs: "Playing")
    assert view.ensure_playback("abcdefghijk")


def test_watch_controls_uses_named_main_player_and_prefers_keyboard_control():
    player_button = Node("button", "Play (k)")
    center_button = Node("button", "Play")
    unrelated = Node("button", "Play (k)")
    player = Node("section", "YouTube Video Player", children=(player_button, center_button))
    player.getAttributes = lambda: ["id:movie_player", "class:html5-video-player ad-created"]
    document = Node(
        "document web",
        children=(Node("complementary", children=(player,)), unrelated),
    )
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, DESKTOP_COORDS=3, STATE_ENABLED=4, STATE_SENSITIVE=5)
    assert view._watch_controls(atspi, (None, document)) is player_button
    player.getAttributes = lambda: ["id:movie_player", "class:html5-video-player ad-showing"]
    assert view._watch_controls(atspi, (None, document)) is None


def test_watch_action_is_only_once_even_without_mpris(monkeypatch):
    monkeypatch.setattr(view, "_matching_playback", lambda *args, **kwargs: None)
    calls = []
    states = iter(["Resuming", "Paused", "Playing"])

    def watch(video_id, *, resume):
        calls.append(resume)
        return next(states)

    monkeypatch.setattr(view, "_watch_playback", watch)
    monkeypatch.setattr(view.time, "sleep", lambda delay: None)
    assert view.ensure_playback("abcdefghijk")
    assert calls == [True, False, False]


def test_watch_reports_playing_mode_even_when_controls_are_hidden(monkeypatch):
    import sys

    player = Node("section", "YouTube Video Player")
    document = Node("document web", children=(player,))
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, DESKTOP_COORDS=3, STATE_ENABLED=4, STATE_SENSITIVE=5)
    monkeypatch.setitem(sys.modules, "pyatspi", atspi)
    monkeypatch.setattr(view, "_active_document", lambda *args, **kwargs: (None, document))
    player.getAttributes = lambda: ["id:movie_player", "class:html5-video-player playing-mode"]
    assert view._watch_playback("abcdefghijk", resume=False) == "Playing"
    player.getAttributes = lambda: ["id:movie_player", "class:html5-video-player playing-mode unstarted-mode"]
    assert view._watch_playback("abcdefghijk", resume=False) is None


def test_mpris_resume_reports_request_separately_from_confirmed_playback(monkeypatch):
    for state, expected in (("Resuming", "Resuming"), ("Playing", "Playing"), ("Paused", None), (None, None)):
        monkeypatch.setattr(view, "_matching_playback", lambda *args, state=state, **kwargs: state)
        assert view.play_if_current("abcdefghijk") == expected


def test_confirmation_after_mpris_resume_never_requests_play_again(monkeypatch):
    requests = []
    states = iter(["Paused", "Playing"])

    def mpris(video_id, *, resume):
        requests.append(resume)
        return next(states)

    def watch(video_id, *, resume):
        requests.append(resume)
        return None

    monkeypatch.setattr(view, "_matching_playback", mpris)
    monkeypatch.setattr(view, "_watch_playback", watch)
    monkeypatch.setattr(view.time, "sleep", lambda delay: None)
    assert view.ensure_playback("abcdefghijk", already_resumed=True)
    assert requests == [False, False, False]


def test_browser_titles_and_focus_metadata(monkeypatch):
    for classes, title in (
        (["com.brave.Browser"], "(6) YouTube - Brave"),
        (["org.mozilla.firefox"], "A video — YouTube — Mozilla Firefox"),
        (["google-chrome-stable"], "YouTube - Google Chrome"),
        (["chromium"], "(17) YouTube - Chromium"),
    ):
        assert view.youtube_window(classes, title)
    for classes, title in (
        (["brave"], "YouTube news - Brave"),
        (["terminal"], "YouTube"),
        (["chrome", "firefox"], "YouTube"),
        (["untrusted-brave"], "YouTube"),
    ):
        assert not view.youtube_window(classes, title)

    window = {"class": "brave-browser", "pid": 123, "address": "0xabc", "title": "YouTube"}
    monkeypatch.setattr(view, "_window_metadata", lambda: window)
    assert view.focus_key() == (123, "0xabc")
    window.update({"class": "terminal", "initialClass": "brave-browser"})
    assert view.focus_key() is None
    assert not view._hyprland_youtube()


def _accessible_browser(monkeypatch, *, role="document web", urls=(), name="Brave Browser", window_pid=123):
    import sys

    document = Node(role)
    document.queryDocument = lambda: SimpleNamespace(getAttributes=lambda: urls)
    window = Node("frame", children=(document,))
    window.get_process_id = lambda: window_pid
    app = Node("application", name, children=(window,))
    atspi = SimpleNamespace(
        STATE_ACTIVE=1,
        STATE_VISIBLE=2,
        STATE_SHOWING=3,
        Registry=SimpleNamespace(getDesktop=lambda index: [app]),
    )
    monkeypatch.setitem(sys.modules, "pyatspi", atspi)
    monkeypatch.setattr(
        view,
        "_window_metadata",
        lambda: {"class": "brave-browser", "pid": 123, "address": "0x123", "title": "(6) YouTube - Brave"},
    )
    return atspi, window, document


def test_document_frame_and_docurl_are_supported(monkeypatch):
    _, _, document = _accessible_browser(
        monkeypatch, role="document frame", urls=["DocURL:https://www.youtube.com/watch?v=abcdefghijk"]
    )
    assert view.foreground_youtube()
    assert view.current_watch_id() == "abcdefghijk"
    document.getState = lambda: SimpleNamespace(contains=lambda state: state == 2)
    assert not view.foreground_youtube()


def test_conflicting_url_never_falls_back(monkeypatch):
    _, _, document = _accessible_browser(monkeypatch, urls={"DocURL": "https://youtube.com/watch?v=abcdefghijk"})
    for conflict in ("", "youtube.com", "http://youtube.com/", "https://example.test/"):
        document.getAttributes = lambda conflict=conflict: [f"document-url:{conflict}"]
        assert not view.foreground_youtube()
        assert view.current_watch_id() is None


def test_title_fallback_is_only_for_absent_accessible_origin(monkeypatch):
    _, _, document = _accessible_browser(monkeypatch)
    assert view.foreground_youtube()
    assert not view.foreground_youtube("LinusTechTips")
    assert view.current_watch_id() is None
    document.queryDocument = lambda: SimpleNamespace(getAttributes=lambda: {"uri": "https://example.test"})
    assert not view.foreground_youtube()


def test_wrong_browser_pid_and_ambiguous_documents_refused(monkeypatch):
    _accessible_browser(monkeypatch, urls={"DocURL": "https://youtube.com/"}, window_pid=444)
    assert not view.foreground_youtube()
    _, window, document = _accessible_browser(monkeypatch, urls={"DocURL": "https://youtube.com/"})
    window.children = (document, Node("document web"))
    assert not view.foreground_youtube()


def test_visible_videos_sort_card_rows_and_pair_unnamed_thumbnails():
    def link(video_id, title, **kwargs):
        return Node("link", title, "https://youtube.com/watch?v=" + video_id, **kwargs)

    first = link("abcdefghijk", "Thumbnail: First title", x=4, y=10, width=40, height=30)
    first.getAttributes = lambda: ["id:thumbnail"]

    first_title = link("abcdefghijk", "First title", x=4, y=44)
    first_title.getAttributes = lambda: ["id:video-title-link"]
    second = link("01234567890", "Second", x=60, y=14, width=40, height=30)
    third = link("abcdefghijl", "Third", x=4, y=85)
    broken = link("55555555555", "broken", x=1, y=1)

    def unsupported():
        raise RuntimeError("Optional interface unsupported")

    broken.queryHyperlink = unsupported
    document = Node(
        "document web",
        width=150,
        height=120,
        children=(
            third,
            second,
            first_title,
            broken,
            first,
            Node("section", "Shorts", children=(link("22222222222", "short", x=2, y=5),)),
            Node("group", "Sponsored", children=(link("33333333333", "ad", x=2, y=5),)),
        ),
    )
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, WINDOW_COORDS=3)
    assert view._videos(document, atspi, 1) == ("abcdefghijk", "First title")
    assert view._videos(document, atspi, 2) == ("01234567890", "Second")
    assert view._videos(document, atspi, 3) == ("abcdefghijl", "Third")
    assert view._videos(document, atspi, 4) is None


def test_focus_cli_requires_exact_stable_target_and_foreground(monkeypatch, capsys):
    calls = []
    keys = iter([(123, "0xabc"), (123, "0xabc")])

    def foreground():
        calls.append(True)
        return True

    monkeypatch.setattr(view, "foreground_youtube", foreground)
    monkeypatch.setattr(view, "focus_key", lambda: next(keys))
    assert view._main(["--check-youtube-focus", "123", "0xabc"]) == 0
    assert calls == [True]
    assert capsys.readouterr().out == ""

    keys = iter([(123, "0xabc"), (123, "0xother")])
    assert view._main(["--check-youtube-focus", "123", "0xabc"]) == 1
    monkeypatch.setattr(view, "focus_key", lambda: (123, "0xabc"))
    monkeypatch.setattr(view, "foreground_youtube", lambda: False)
    assert view._main(["--check-youtube-focus", "123", "0xabc"]) == 1
    assert view._main(["--check-youtube-focus", "123", "unexpected"]) == 1
    assert view._main(["--invalid", "123", "0xabc"]) == 1
    assert capsys.readouterr().out == ""


def test_watch_page_ignores_unrecognized_links_and_comments():
    def link(video_id, title, element_id):
        node = Node("link", title, "https://youtube.com/watch?v=" + video_id)
        node.getAttributes = lambda: [f"id:{element_id}"]
        return node

    comments = Node("group", "Comments", children=(link("12345678901", "Comment suggestion", "video-title-link"),))
    document = Node(
        "document web",
        children=(
            link("11111111111", "Unrecognized link", "other-link"),
            comments,
            link("22222222222", "Real visible card", "video-title-link"),
        ),
    )
    document.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"docurl": "https://youtube.com/watch?v=abcdefghijk"}
    )
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, DESKTOP_COORDS=3)
    assert view._videos(document, atspi, 1) == ("22222222222", "Real visible card")
    assert view._videos(document, atspi, 2) is None


def _click_fixture(monkeypatch):
    import sys

    first = Node("link", "First", "https://youtube.com/watch?v=abcdefghijk", x=0, y=0)
    second = Node("link", "Second", "https://youtube.com/watch?v=12345678901", x=20, y=0)
    thumbnail = Node("link", "Thumbnail: Second", second.uri, x=12, y=0)
    thumbnail.getAttributes = lambda: ["id:thumbnail"]
    second.getAttributes = lambda: ["id:video-title-link"]
    doc = Node("document web", children=(second, thumbnail, first), width=100, height=100)
    doc.queryDocument = lambda: SimpleNamespace(getAttributes=lambda: {"uri": "https://youtube.com/"})
    window = Node("frame", children=(doc,))
    window.get_process_id = lambda: 123
    atspi = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, STATE_ENABLED=3, STATE_SENSITIVE=4, WINDOW_COORDS=5)
    monkeypatch.setitem(sys.modules, "pyatspi", atspi)
    monkeypatch.setattr(view, "_active_document", lambda *args, **kwargs: (window, doc))
    monkeypatch.setattr(view, "focus_key", lambda: (123, "0xabc"))
    monkeypatch.setattr(view, "_clicked_window", None)
    clicks = []
    for link in (first, second, thumbnail):
        link.queryAction = lambda link=link: SimpleNamespace(
            nActions=2,
            getName=lambda index: ("jump", "showContextMenu")[index],
            doAction=lambda index: clicks.append((link, index)),
        )
    return doc, window, first, second, thumbnail, clicks


def test_clicks_real_selected_title_once(monkeypatch):
    _, _, _, second, _, clicks = _click_fixture(monkeypatch)
    assert view.click_visible_video(2, focus=(123, "0xabc")) == ("12345678901", "Second")
    assert clicks == [(second, 0)]


def test_click_rejects_new_tab_download_disabled_and_dialog(monkeypatch):
    import pytest

    doc, _, _, second, _, clicks = _click_fixture(monkeypatch)
    for extra in ("target:_blank", "download:save", "aria-disabled:true"):
        second.getAttributes = lambda extra=extra: ["id:video-title-link", extra]
        with pytest.raises(view.SelectionChanged):
            view.click_visible_video(2, focus=(123, "0xabc"))
    second.getAttributes = lambda: ["id:video-title-link"]
    second.getState = lambda: SimpleNamespace(contains=lambda state: state != 3)
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(2, focus=(123, "0xabc"))
    second.getState = lambda: SimpleNamespace(contains=lambda state: True)
    doc.children += (Node("dialog", "Consent"),)
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(2, focus=(123, "0xabc"))
    assert not clicks


def test_click_never_retries_after_action_exception(monkeypatch):
    _, _, _, second, _, clicks = _click_fixture(monkeypatch)

    def fail(index):
        clicks.append(index)
        raise RuntimeError("May already have clicked")

    second.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda index: "click", doAction=fail)
    assert view.click_visible_video(2, focus=(123, "0xabc")) == ("12345678901", "Second")
    assert clicks == [0]


def test_click_aborts_replaced_target_and_focus_change(monkeypatch):
    import pytest

    doc, _, _, second, _, clicks = _click_fixture(monkeypatch)
    original = view._select_video

    def replaced(*args, **kwargs):
        result = original(*args, **kwargs)
        if result is not None:
            second.x += 1
        return result

    monkeypatch.setattr(view, "_select_video", replaced)
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(2, focus=(123, "0xabc"))
    assert not clicks
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(1, focus=(123, "0xdead"))
    assert not clicks


def test_listing_matches_exact_search_and_unfiltered_channel(monkeypatch):
    doc, *_ = _click_fixture(monkeypatch)
    url = ["https://youtube.com/results?search_query=some+video"]
    doc.queryDocument = lambda: SimpleNamespace(getAttributes=lambda: {"uri": url[0]})
    assert view.listing_matches(search="some video")
    assert not view.listing_matches(search="other video")
    url[0] += "&sp=abc"
    assert not view.listing_matches(search="some video")
    url[0] = "https://youtube.com/@LinusTechTips/videos"
    assert view.listing_matches(channel="linustechtips")
    url[0] += "?sort=p"
    assert not view.listing_matches(channel="linustechtips")
    url[0] = "https://youtube.com/@LinusTechTips"
    assert not view.listing_matches(channel="linustechtips")


def test_confirm_requires_exact_watch_and_local_player(monkeypatch):
    doc, *_ = _click_fixture(monkeypatch)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )
    calls = []

    def watch(video_id, *, resume, expected_window, focus):
        calls.append((video_id, resume, focus))
        return "Playing"

    monkeypatch.setattr(view, "_watch_playback", watch)
    assert view.confirm_clicked_video("12345678901", focus=(123, "0xabc"), allow_resume=False)
    assert calls == [("12345678901", False, (123, "0xabc"))]
    assert not view.confirm_clicked_video("12345678901", focus=(123, "0xdead"), allow_resume=False)


def test_confirm_never_resumes_twice_and_observes_hosted_result(monkeypatch):
    doc, *_ = _click_fixture(monkeypatch)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )
    now = [0.0]
    monkeypatch.setattr(view.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(view.time, "sleep", lambda period: now.__setitem__(0, now[0] + period))
    requested = []

    def watch(video_id, *, resume, expected_window, focus):
        requested.append(resume)
        return "Resuming" if resume else "Paused"

    monkeypatch.setattr(view, "_watch_playback", watch)
    assert not view.confirm_clicked_video("12345678901", focus=(123, "0xabc"), timeout=2)
    assert requested.count(True) == 1
    now[0] = 0
    requested.clear()
    assert not view.confirm_clicked_video("12345678901", focus=(123, "0xabc"), timeout=2, allow_resume=False)
    assert requested and not any(requested)


def test_channel_latest_requires_selected_chip_and_unscrolled_listing(monkeypatch):
    import pytest

    doc, _, first, _, _, clicks = _click_fixture(monkeypatch)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/@LinusTechTips/videos"}
    )
    chip = Node("toggle button", "Latest", y=10)
    heading = Node("heading", "Linus Tech Tips", y=0)
    chip.getAttributes = lambda: ["aria-pressed:true"]
    first.y = 30
    doc.children = (heading, chip, first)
    assert view.click_visible_video(1, focus=(123, "0xabc"), channel="LinusTechTips") == ("abcdefghijk", "First")
    assert clicks == [(first, 0)]
    clicks.clear()

    chip.name = "Popular"
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(1, focus=(123, "0xabc"), channel="LinusTechTips")
    chip.name = "Latest"
    doc.children = (chip, first)
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(1, focus=(123, "0xabc"), channel="LinusTechTips")
    scrollbar = Node("scroll bar", y=0)
    scrollbar.queryValue = lambda: SimpleNamespace(currentValue=10, minimumValue=0)
    doc.children = (heading, chip, scrollbar, first)
    with pytest.raises(view.SelectionChanged):
        view.click_visible_video(1, focus=(123, "0xabc"), channel="LinusTechTips")
    assert not clicks


def test_latest_visibility_requires_the_same_tab_and_selected_sort(monkeypatch):
    doc, _, first, _, _, clicks = _click_fixture(monkeypatch)
    focus = (123, "0xabc")
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/@LinusTechTips/videos"}
    )
    chip = Node("toggle button", "Latest", y=10)
    chip.getAttributes = lambda: ["aria-pressed:true"]
    doc.children = (Node("heading", "Linus Tech Tips", y=0), chip, first)
    binding = view.page_key(focus)
    assert view.latest_card_visibility(channel="LinusTechTips", focus=focus, expected_page=binding) is True
    first.y = 1000
    assert view.latest_card_visibility(channel="LinusTechTips", focus=focus, expected_page=binding) is False
    chip.name = "Popular"
    assert view.latest_card_visibility(channel="LinusTechTips", focus=focus, expected_page=binding) is None
    assert clicks == []


def test_safe_link_without_action_interface_can_fall_back(monkeypatch):
    _, _, _, second, thumbnail, clicks = _click_fixture(monkeypatch)

    def unsupported():
        raise NotImplementedError

    second.queryAction = unsupported
    thumbnail.queryAction = unsupported
    assert view.click_visible_video(2, focus=(123, "0xabc")) is None
    assert not clicks


def test_same_card_thumbnail_can_replace_unactionable_title(monkeypatch):
    _, _, _, second, thumbnail, clicks = _click_fixture(monkeypatch)

    def unsupported():
        raise NotImplementedError

    second.queryAction = unsupported
    assert view.click_visible_video(2, focus=(123, "0xabc")) == ("12345678901", "Second")
    assert clicks == [(thumbnail, 0)]


def test_confirm_navigation_consumes_direct_binding_without_player_action(monkeypatch):
    doc, _, _, _, _, clicks = _click_fixture(monkeypatch)
    assert view.click_visible_video(2, focus=(123, "0xabc")) == ("12345678901", "Second")
    assert len(clicks) == 1
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )

    def unexpected(*args, **kwargs):
        raise AssertionError("Navigation confirmation must never request playback")

    monkeypatch.setattr(view, "_watch_playback", unexpected)
    assert view.confirm_clicked_navigation("12345678901", focus=(123, "0xabc"))
    assert view._clicked_window is None
    assert len(clicks) == 1


def test_confirm_navigation_rejects_wrong_focus_and_window(monkeypatch):
    doc, _, _, _, _, clicks = _click_fixture(monkeypatch)
    assert view.click_visible_video(2, focus=(123, "0xabc")) == ("12345678901", "Second")
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )
    other_window = Node("frame", children=(doc,))
    other_window.get_process_id = lambda: 123
    monkeypatch.setattr(view, "_active_document", lambda *args, **kwargs: (other_window, doc))
    assert not view.confirm_clicked_navigation("12345678901", focus=(123, "0xabc"))
    assert not view.confirm_clicked_navigation("12345678901", focus=(123, "0xdef"))
    assert len(clicks) == 1


def test_confirm_navigation_can_observe_hosted_focus_binding(monkeypatch):
    doc, *_ = _click_fixture(monkeypatch)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )
    assert view.confirm_clicked_navigation("12345678901", focus=(123, "0xabc"))
    assert not view.confirm_clicked_navigation("12345678901", focus=None)


def _player_view_fixture(monkeypatch, label="Full screen (f)", classes="html5-video-player paused-mode"):
    doc, window, *_ = _click_fixture(monkeypatch)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=12345678901"}
    )
    button = Node("button", label)
    player = Node("section", "YouTube Video Player", children=(button,))
    attributes = ["id:movie_player", "class:" + classes]
    player.getAttributes = lambda: attributes
    doc.children = (player,)
    actions = []

    def activate(index):
        actions.append(index)
        current = view._view_label(button.name, "fullscreen")
        if current is not None:
            button.name = "Full screen (f)" if current else "Exit full screen (f)"
        else:
            current = view._view_label(button.name, "theater")
            button.name = "Theater mode (t)" if current else "Default view (t)"
        return True

    button.queryAction = lambda: SimpleNamespace(
        nActions=2,
        getName=lambda index: ("press", "showContextMenu")[index],
        doAction=activate,
    )
    monkeypatch.setattr(view.time, "sleep", lambda seconds: None)
    return doc, window, player, button, attributes, actions


def test_display_controls_activate_paused_player_and_inverse(monkeypatch):
    _, _, _, _, _, actions = _player_view_fixture(monkeypatch)
    focus = (123, "0xabc")
    assert view.player_view_state("fullscreen", focus=focus, video_id="12345678901") is False
    assert view.set_player_view("fullscreen", True, focus=focus) == "changed"
    assert view.player_view_state("fullscreen", focus=focus, video_id="12345678901") is True
    assert view.set_player_view("fullscreen", True, focus=focus) == "already"
    assert actions == [0]
    assert view.set_player_view("fullscreen", False, focus=focus) == "changed"
    assert actions == [0, 0]


def test_theater_controls_exact_inverse_not_big_mode(monkeypatch):
    _, _, _, button, _, actions = _player_view_fixture(
        monkeypatch, label="  THEATRE  MODE ( t ) ", classes="html5-video-player paused-mode ytp-big-mode"
    )
    focus = (123, "0xabc")
    assert view.set_player_view("theater", True, focus=focus) == "changed"
    assert button.name == "Default view (t)"
    assert view.set_player_view("theater", False, focus=focus) == "changed"
    assert actions == [0, 0]


def test_fullscreen_positive_player_css_without_control(monkeypatch):
    _, _, player, _, _, actions = _player_view_fixture(
        monkeypatch, classes="html5-video-player paused-mode ytp-fullscreen"
    )
    player.children = ()
    focus = (123, "0xabc")
    assert view.set_player_view("fullscreen", True, focus=focus) == "already"
    assert view.set_player_view("fullscreen", False, focus=focus) == "unavailable"
    assert not actions


def test_display_controls_block_ads_dialog_ambiguity_and_stale_focus(monkeypatch):
    doc, _, player, button, attributes, actions = _player_view_fixture(monkeypatch)
    focus = (123, "0xabc")
    assert view.set_player_view("fullscreen", True, focus=(123, "0xother")) == "blocked"
    attributes[1] += " ad-showing"
    assert view.set_player_view("fullscreen", True, focus=focus) == "blocked"
    attributes[1] = "class:html5-video-player paused-mode"
    doc.children = (player, Node("dialog", "Consent"))
    assert view.set_player_view("fullscreen", True, focus=focus) == "blocked"
    doc.children = (player,)
    player.children = (button, Node("button", "Fullscreen (f)"))
    assert view.set_player_view("fullscreen", True, focus=focus) == "blocked"
    player.children = (button,)
    button.getState = lambda: SimpleNamespace(contains=lambda state: state != 4)
    assert view.set_player_view("fullscreen", True, focus=focus) == "blocked"
    assert not actions


def test_display_control_never_retries_failed_action(monkeypatch):
    _, _, _, button, _, actions = _player_view_fixture(monkeypatch)

    def activate(index):
        actions.append(index)
        raise RuntimeError("The action might already have occurred")

    button.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda index: "press", doAction=activate)
    assert view.set_player_view("fullscreen", True, focus=(123, "0xabc")) == "unconfirmed"
    assert actions == [0]


def test_display_control_revalidates_target_and_passive_exact_id(monkeypatch):
    doc, _, _, button, _, actions = _player_view_fixture(monkeypatch)
    focus = (123, "0xabc")
    assert view.player_view_state("fullscreen", focus=focus, video_id="abcdefghijk") is None
    assert view.set_player_view("fullscreen", True, focus=focus, video_id="abcdefghijk") == "blocked"

    def get_action():
        doc.queryDocument = lambda: SimpleNamespace(
            getAttributes=lambda: {"uri": "https://youtube.com/watch?v=abcdefghijk"}
        )
        return SimpleNamespace(nActions=1, getName=lambda index: "press", doAction=actions.append)

    button.queryAction = get_action
    assert view.set_player_view("fullscreen", True, focus=focus) == "blocked"
    assert not actions


def test_display_control_rejects_duplicate_watch_tab_after_dispatch_snapshot(monkeypatch):
    doc, window, _, _, _, actions = _player_view_fixture(monkeypatch)
    focus = (123, "0xabc")
    tab_a, tab_b = object(), object()
    monkeypatch.setattr(view, "_selected_browser_tab", lambda _window, _atspi: tab_b)
    page_a = view.PageBinding(window, object(), "https://youtube.com/watch?v=12345678901", tab_a)
    assert view._document_urls(doc) == [page_a.uri]
    assert view.set_player_view("fullscreen", True, focus=focus, expected_page=page_a) == "blocked"
    assert not actions

    page_b = view.PageBinding(window, doc, page_a.uri, tab_b)
    assert view.set_player_view("fullscreen", True, focus=focus, expected_page=page_b) == "changed"
    assert actions == [0]


def test_player_watch_focus_cli(monkeypatch):
    doc, _, _, _, _, _ = _player_view_fixture(monkeypatch)
    assert view._main(["--check-youtube-focus", "123", "0xabc", "12345678901"]) == 0
    assert view._main(["--check-youtube-focus", "123", "0xabc", "abcdefghijk"]) == 1
    doc.children = ()
    assert view._main(["--check-youtube-focus", "123", "0xabc", "12345678901"]) == 1


def test_display_focus_cli_requires_opposite_known_state(monkeypatch):
    doc, _, player, button, _, _ = _player_view_fixture(monkeypatch)
    command = ["--check-youtube-focus", "123", "0xabc", "12345678901", "fullscreen"]
    assert view._main([*command, "on"]) == 0
    assert view._main([*command, "off"]) == 1
    assert view._main([*command, "unknown"]) == 1
    assert view._main([*command[:4], "invalid", "on"]) == 1
    button.name = "Exit full screen (f)"
    assert view._main([*command, "on"]) == 1
    assert view._main([*command, "off"]) == 0
    assert view._main([*command[:4], "theater", "on"]) == 1
    player.children = ()
    assert view._main([*command, "off"]) == 1
    player.children = (button,)
    doc.queryDocument = lambda: SimpleNamespace(
        getAttributes=lambda: {"uri": "https://youtube.com/watch?v=abcdefghijk"}
    )
    assert view._main([*command, "off"]) == 1


def test_fullscreen_renamed_player_can_confirm_and_exit(monkeypatch):
    doc, _, player, button, attributes, actions = _player_view_fixture(monkeypatch)
    player.width, player.height = doc.width, doc.height
    player.role = "landmark"

    def activate(index):
        actions.append(index)
        if len(actions) == 1:
            player.name = "Fullscreen player"
            attributes[1] += " ytp-fullscreen"
            button.name = "Exit full screen (f)"
        else:
            player.name = "YouTube Video Player"
            attributes[1] = "class:playing-mode"
            button.name = "Full screen (f)"

    button.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda index: "press", doAction=activate)
    focus = (123, "0xabc")
    assert view.set_player_view("fullscreen", True, focus=focus) == "changed"
    assert view.player_view_state("fullscreen", focus=focus, video_id="12345678901") is True
    assert view.set_player_view("fullscreen", True, focus=focus) == "already"
    assert view.set_player_view("fullscreen", False, focus=focus) == "changed"
    assert actions == [0, 0]


def test_fullscreen_repaint_after_click_waits_without_retry(monkeypatch):
    doc, _, player, button, attributes, actions = _player_view_fixture(monkeypatch)
    player.width, player.height = doc.width, doc.height

    def activate(index):
        actions.append(index)
        player.name = ""
        attributes[1] = "class:"
        player.children = ()

    def repaint(seconds):
        attributes[1] = "class:playing-mode ytp-fullscreen"
        player.children = (button,)
        button.name = "Exit fullscreen (f)"

    monkeypatch.setattr(view.time, "sleep", repaint)
    button.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda index: "press", doAction=activate)
    assert view.set_player_view("fullscreen", True, focus=(123, "0xabc")) == "changed"
    assert actions == [0]


def test_renamed_player_requires_full_viewport_and_unique_id(monkeypatch):
    doc, _, player, _, attributes, actions = _player_view_fixture(
        monkeypatch, label="Exit full screen (f)", classes="playing-mode ytp-fullscreen"
    )
    player.name = ""
    focus = (123, "0xabc")
    assert view.set_player_view("fullscreen", False, focus=focus) == "blocked"
    player.width, player.height = doc.width, doc.height
    attributes[1] = "class:playing-mode"
    assert view.set_player_view("fullscreen", False, focus=focus) == "blocked"
    attributes[1] = "class:playing-mode ytp-fullscreen"
    other = Node("section", "Other", width=doc.width, height=doc.height)
    other.getAttributes = lambda: ["id:movie_player", "class:playing-mode ytp-fullscreen"]
    doc.children = (player, other)
    assert view.set_player_view("fullscreen", False, focus=focus) == "blocked"
    doc.children = (player,)
    attributes[1] += " ad-showing"
    assert view.set_player_view("fullscreen", False, focus=focus) == "blocked"
    assert not actions


def test_fullscreen_repaint_aborts_if_focus_changes(monkeypatch):
    _, _, player, button, attributes, actions = _player_view_fixture(monkeypatch)
    current = [(123, "0xabc")]
    monkeypatch.setattr(view, "focus_key", lambda: current[0])

    def activate(index):
        actions.append(index)
        player.name = ""
        attributes[1] = "class:"
        current[0] = (123, "0xdef")

    button.queryAction = lambda: SimpleNamespace(nActions=1, getName=lambda index: "press", doAction=activate)
    assert view.set_player_view("fullscreen", True, focus=(123, "0xabc")) == "unconfirmed"
    assert actions == [0]
