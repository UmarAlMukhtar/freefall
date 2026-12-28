"""Read-only channel discovery bound to the active YouTube accessibility document."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


SOURCE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/youtube_view.py"
SPEC = importlib.util.spec_from_file_location("voice_channel_view", SOURCE)
view = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(view)

AT = SimpleNamespace(
    STATE_SHOWING=1,
    STATE_VISIBLE=2,
    STATE_ENABLED=3,
    STATE_SENSITIVE=4,
    WINDOW_COORDS=5,
    STATE_EXPANDED=6,
    STATE_SELECTED=7,
)
FOCUS = (842, "0xaaa")


class Node:
    def __init__(
        self,
        role,
        name="",
        uri="",
        children=(),
        *,
        visible=True,
        enabled=True,
        x=0,
        y=0,
        height=100,
        attrs=None,
        expanded=False,
        selected=False,
    ):
        self.role = role
        self.name = name
        self.uri = uri
        self.children = children
        self.visible = visible
        self.enabled = enabled
        self.x = x
        self.y = y
        self.height = height
        self.expanded = expanded
        self.selected = selected
        self.attrs = attrs or {}

    def __iter__(self):
        return iter(self.children)

    def getRoleName(self):
        return self.role

    def getState(self):
        return SimpleNamespace(
            contains=lambda state: {
                1: self.visible,
                2: self.visible,
                3: self.enabled,
                4: self.enabled,
                6: self.expanded,
                7: self.selected,
            }.get(state, False)
        )

    def getAttributes(self):
        return self.attrs

    def queryDocument(self):
        return SimpleNamespace(getAttributes=lambda: {"DocURL": self.uri})

    def queryComponent(self):
        return SimpleNamespace(getExtents=lambda _: SimpleNamespace(x=self.x, y=self.y, width=100, height=self.height))

    def queryHyperlink(self):
        return SimpleNamespace(getURI=lambda _: self.uri)

    def get_process_id(self):
        return FOCUS[0]


def link(title, path, **kwargs):
    return Node("link", title, "https://www.youtube.com" + path, **kwargs)


@pytest.fixture
def fixture_view(monkeypatch):
    state = SimpleNamespace(
        focus=FOCUS, document=Node("document web", uri="https://www.youtube.com/results?search_query=tech")
    )
    window = Node("frame")
    monkeypatch.setitem(sys.modules, "pyatspi", AT)
    monkeypatch.setattr(view, "focus_key", lambda: state.focus)
    monkeypatch.setattr(view, "_active_document", lambda _: (window, state.document))
    return state


def test_visible_channel_names_distinct_handles_preserved(fixture_view):
    fixture_view.document.children = (
        link("Tech", "/@TechOne"),
        link("Tech", "/@TechOne/videos"),
        link("Tech", "/@TechTwo"),
        link("@TechTwo", "/@TechTwo"),
        Node("group", "Sponsored", children=(link("Organic looking", "/@Sponsor"),)),
        Node("navigation", children=(link("Related", "/@Navigation"),)),
        link("Hidden", "/@Hidden", visible=False),
        link("Disabled", "/@Disabled", enabled=False),
        link("Offscreen", "/@Offscreen", x=200),
        link("Ad by class", "/@Ads", attrs={"class": "ytd-ad-slot-renderer"}),
        link("@DifferentHandle", "/@Impersonator"),
    )
    assert view.visible_channels(focus=FOCUS, search="tech") == [
        ("Tech", "TechOne"),
        ("Tech", "TechTwo"),
        ("TechTwo", "TechTwo"),
    ]


@pytest.mark.parametrize(
    "uri",
    [
        "https://youtube.com.evil.test/@Fake",
        "https://youtube.com@evil.test/@Fake",
        "https://evil.test/@Fake",
        "http://youtube.com/@Fake",
        "https://youtube.com/redirect?q=%2F%40Fake",
        "https://youtube.com/@Fake?redirect=1",
        "https://youtube.com/@Fake#fragment",
        "https://youtube.com/@Fake/shorts",
        "https://youtube.com/@Fake%2Fvideos",
        "https://youtube.com/@Fake/videos/extra",
        "https://youtube.com/@Fake/videos?x=y",
    ],
)
def test_channel_uri_is_exact_host_and_path(fixture_view, uri):
    fixture_view.document.children = (Node("link", "Fake", uri),)
    assert view.visible_channels(focus=FOCUS, search="tech") == []


def test_active_channel_handle_and_verified_title(fixture_view):
    fixture_view.document.uri = "https://www.youtube.com/@TechOne/videos"
    fixture_view.document.name = "Technology - YouTube"
    fixture_view.document.children = (Node("heading", "Technology"),)
    assert view.visible_channels(focus=FOCUS) == [("TechOne", "TechOne"), ("Technology", "TechOne")]
    fixture_view.document.children = ()
    assert view.visible_channels(focus=FOCUS) == [("TechOne", "TechOne")]
    fixture_view.document.uri = "https://www.youtube.com/@TechOne"
    assert view.visible_channels(focus=FOCUS) == [("TechOne", "TechOne")]


def test_search_listing_requires_exact_query(fixture_view):
    fixture_view.document.children = (link("Tech", "/@TechOne"),)
    assert view.visible_channels(focus=FOCUS, search="another") == []
    fixture_view.document.uri += "&unexpected=extra"
    assert view.visible_channels(focus=FOCUS, search="tech") == []


def test_changed_focus_and_url_invalidates_results(fixture_view, monkeypatch):
    fixture_view.document.children = (link("Tech", "/@TechOne"),)
    original = view._visible_channel_pairs

    def change_focus(*args):
        result = original(*args)
        fixture_view.focus = (842, "0xbbb")
        return result

    monkeypatch.setattr(view, "_visible_channel_pairs", change_focus)
    assert view.visible_channels(focus=FOCUS) == []
    fixture_view.focus = FOCUS

    def change_url(*args):
        result = original(*args)
        fixture_view.document.uri = "https://www.youtube.com/results?search_query=else"
        return result

    monkeypatch.setattr(view, "_visible_channel_pairs", change_url)
    assert view.visible_channels(focus=FOCUS) == []


def test_dialog_blocks_channel_discovery(fixture_view):
    fixture_view.document.children = (link("Tech", "/@TechOne"), Node("dialog", "Sign in"))
    assert view.visible_channels(focus=FOCUS) == []


def test_initial_latest_evidence_absent_is_retryable_before_selection(fixture_view, monkeypatch):
    fixture_view.document.uri = "https://www.youtube.com/@TechOne/videos"
    monkeypatch.setattr(view, "_latest_at_top", lambda *args: False)
    monkeypatch.setattr(view, "_select_video", lambda *args, **kwargs: pytest.fail("Must not select a card yet"))
    with pytest.raises(view.ListingNotReady):
        view.click_visible_video(1, focus=FOCUS, channel="TechOne")


def test_latest_evidence_loss_after_selection_is_terminal(fixture_view, monkeypatch):
    fixture_view.document.uri = "https://www.youtube.com/@TechOne/videos"
    checks = iter([True, False])
    monkeypatch.setattr(view, "_latest_at_top", lambda *args: next(checks))
    selected = link("A video", "/watch?v=abcdefghijk")
    monkeypatch.setattr(
        view, "_select_video", lambda *args, **kwargs: ("abcdefghijk", "A video", selected, (0, 0, 1, 1))
    )
    monkeypatch.setattr(view, "_link_action", lambda *args: (None, 0))
    with pytest.raises(view.SelectionChanged) as rejected:
        view.click_visible_video(1, focus=FOCUS, channel="TechOne")
    assert type(rejected.value) is view.SelectionChanged


def test_initial_latest_failure_with_changed_focus_is_terminal(fixture_view, monkeypatch):
    fixture_view.document.uri = "https://www.youtube.com/@TechOne/videos"

    def changed(*args):
        fixture_view.focus = (842, "0xbbb")
        return False

    monkeypatch.setattr(view, "_latest_at_top", changed)
    with pytest.raises(view.SelectionChanged) as rejected:
        view.click_visible_video(1, focus=FOCUS, channel="TechOne")
    assert type(rejected.value) is view.SelectionChanged


def sort_tree(label="Latest", *, expanded=False, hidden=False, conflicting=False, heading=True):
    labels = [Node("static", label, visible=not hidden, y=210, height=20)]
    if conflicting:
        labels.append(Node("static", "Oldest", y=235, height=20))
    combo = Node(
        "combo box",
        children=(Node("section", children=(Node("section", children=labels),)),),
        attrs={"xml-roles": "combobox"},
        expanded=expanded,
        y=200,
        height=45,
    )
    tabs = Node("page tab list", children=(combo,), attrs={"xml-roles": "tablist"}, y=200, height=45)
    children = ([Node("heading", "Technology", y=20, height=80)] if heading else []) + [tabs]
    document = Node("document web", children=children, height=700)
    return document, combo


@pytest.mark.parametrize("label", ["Latest", "Newest", "Most recent"])
def test_collapsed_sort_combo_visible_selected_label(label):
    document, _ = sort_tree(label)
    assert view._latest_at_top(document, AT)


@pytest.mark.parametrize(
    "options",
    [
        {"expanded": True},
        {"hidden": True},
        {"conflicting": True},
        {"heading": False},
        {"label": "Popular"},
        {"label": "Oldest"},
    ],
)
def test_sort_combo_fails_closed_when_selection_or_top_unclear(options):
    document, _ = sort_tree(**options)
    assert not view._latest_at_top(document, AT)


def test_static_label_outside_sort_combo_is_not_latest_selection():
    document, _ = sort_tree()
    document.children = (document.children[0], Node("static", "Latest", y=210, height=20))
    assert not view._latest_at_top(document, AT)


def test_latest_combobox_with_conflicting_selected_chip_is_not_trusted():
    document, _ = sort_tree()
    document.children.append(Node("toggle button", "Popular", y=250, height=30, selected=True))
    assert not view._latest_at_top(document, AT)


def test_latest_combobox_with_conflicting_accessible_value_is_not_trusted():
    document, combo = sort_tree()
    combo.attrs["aria-valuetext"] = "Popular"
    assert not view._latest_at_top(document, AT)


def test_sort_combo_ads_and_dialogs_are_not_trusted():
    document, combo = sort_tree()
    combo.attrs["class"] = "ytd-ad-slot-renderer"
    assert not view._latest_at_top(document, AT)
    combo.attrs.pop("class")
    document.children.append(Node("dialog", "Sign in", y=300, height=100))
    assert not view._latest_at_top(document, AT)
