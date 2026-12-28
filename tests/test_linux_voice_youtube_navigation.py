"""Read-only fixture trees exercise exact same-tab channel link activation."""

import importlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
try:
    nav = importlib.import_module("youtube_navigation")
finally:
    sys.path.pop(0)


FOCUS = (842, "0xaaa")
SEARCH = "https://www.youtube.com/results?search_query=tech"
HOME = "https://www.youtube.com/@TechOne"
VIDEOS = HOME + "/videos"
AT = SimpleNamespace(STATE_SHOWING=1, STATE_VISIBLE=2, STATE_ENABLED=3, STATE_SENSITIVE=4, WINDOW_COORDS=5)


class Node:
    def __init__(self, role, name="", uri="", children=(), *, attrs=None, visible=True, enabled=True, click=None):
        self.role = role
        self.name = name
        self.uri = uri
        self.children = children
        self.attrs = attrs or {}
        self.visible = visible
        self.enabled = enabled
        self.click = click
        self.calls = []
        self.action_index = 0

    def __iter__(self):
        return iter(self.children)

    def getRoleName(self):
        return self.role

    def getState(self):
        return SimpleNamespace(contains=lambda state: self.visible if state in (1, 2) else self.enabled)

    def getAttributes(self):
        return self.attrs

    def get_process_id(self):
        return FOCUS[0]

    def queryDocument(self):
        return SimpleNamespace(getAttributes=lambda: {"DocURL": self.uri})

    def queryComponent(self):
        return SimpleNamespace(getExtents=lambda _: SimpleNamespace(x=0, y=0, width=100, height=100))

    def queryHyperlink(self):
        return SimpleNamespace(getURI=lambda _: self.uri)

    def queryAction(self):
        def perform(index):
            self.calls.append(index)
            if self.click:
                self.click()
            return True

        return SimpleNamespace(
            nActions=self.action_index + 1,
            getName=lambda index: "click" if index == self.action_index else "other",
            doAction=perform,
        )


@pytest.fixture
def browser(monkeypatch):
    state = SimpleNamespace(focus=FOCUS, document=Node("document web", uri=SEARCH))
    window = Node("frame")
    monkeypatch.setitem(sys.modules, "pyatspi", AT)
    monkeypatch.setattr(nav.view, "focus_key", lambda: state.focus)
    monkeypatch.setattr(nav.view, "_active_document", lambda _: (window, state.document))
    monkeypatch.setattr(nav.time, "sleep", lambda _: None)
    return state


def test_direct_videos_link_is_clicked_once(browser):
    link = Node("link", "TechOne", VIDEOS, click=lambda: setattr(browser.document, "uri", VIDEOS))
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "opened"
    assert link.calls == [0]


def test_channel_home_then_its_real_videos_tab(browser):
    def videos():
        browser.document.uri = VIDEOS

    tab = Node("link", "Videos", VIDEOS, click=videos)

    def home():
        browser.document.uri = HOME
        browser.document.children = (Node("navigation", children=(tab,)),)

    link = Node("link", "TechOne", HOME, click=home)
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "opened"
    assert link.calls == [0]
    assert tab.calls == [0]


def test_home_already_focused_missing_tab_is_absent(browser):
    browser.document.uri = HOME
    assert nav.open_visible_channel("TechOne", focus=FOCUS) == "absent"


def test_existing_videos_requires_no_activation(browser):
    browser.document.uri = VIDEOS
    assert nav.open_visible_channel("TechOne", focus=FOCUS) == "opened"


def test_no_second_click_after_unconfirmed_navigation(browser):
    link = Node("link", "TechOne", HOME)
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert link.calls == [0]


def test_navigation_to_wrong_handle_is_blocked(browser):
    link = Node("link", "TechOne", HOME, click=lambda: setattr(browser.document, "uri", HOME + "Fake"))
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert link.calls == [0]


def test_ads_not_activated_and_modal_blocks(browser):
    link = Node("link", "TechOne", VIDEOS)
    browser.document.children = (Node("group", "Sponsored", children=(link,)),)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "absent"
    browser.document.children = (link, Node("dialog", "Sign in"))
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert not link.calls


@pytest.mark.parametrize("attrs", [{"target": "_blank"}, {"download": ""}, {"aria-disabled": "true"}])
def test_unsafe_target_never_activated(browser, attrs):
    link = Node("link", "TechOne", VIDEOS, attrs=attrs)
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert not link.calls


def test_replaced_url_before_activation_blocks(browser, monkeypatch):
    link = Node("link", "TechOne", VIDEOS)
    browser.document.children = (link,)
    original = nav._visible_link
    count = 0

    def replace(*args, **kwargs):
        nonlocal count
        selected = original(*args, **kwargs)
        count += 1
        if count == 2:
            browser.document.uri = "https://youtube.com/results?search_query=other"
        return selected

    monkeypatch.setattr(nav, "_visible_link", replace)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert not link.calls


def test_focus_change_during_click_stops_further_navigation(browser):
    tab = Node("link", "Videos", VIDEOS)

    def changed():
        browser.document.uri = HOME
        browser.document.children = (tab,)
        browser.focus = (842, "0xbbb")

    link = Node("link", "TechOne", HOME, click=changed)
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "blocked"
    assert link.calls == [0]
    assert not tab.calls


def test_nonzero_action_index_is_passed_directly(browser):
    link = Node("link", "TechOne", VIDEOS, click=lambda: setattr(browser.document, "uri", VIDEOS))
    link.action_index = 2
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "opened"
    assert link.calls == [2]


def test_new_channel_waits_for_its_videos_tab(browser, monkeypatch):
    tab = Node("link", "Videos", VIDEOS, click=lambda: setattr(browser.document, "uri", VIDEOS))

    def home():
        browser.document.uri = HOME
        browser.document.children = ()

    def publish_tabs(_):
        browser.document.children = (Node("navigation", children=(tab,)),)

    monkeypatch.setattr(nav.time, "sleep", publish_tabs)
    link = Node("link", "TechOne", HOME, click=home)
    browser.document.children = (link,)
    assert nav.open_visible_channel("TechOne", focus=FOCUS, search="tech") == "opened"
    assert link.calls == [0]
    assert tab.calls == [0]
