"""Read the active YouTube document and resume only matching paused media."""

import json
import os
import re
import subprocess
import sys
import time
import unicodedata
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_SKIP = {
    "complementary",
    "navigation",
    "banner",
    "footer",
    "form",
    "entry",
    "password text",
    "editable text",
    "menu",
    "menu bar",
    "tool bar",
    "document web",
    "document frame",
    "iframe",
}
_AD = re.compile(r"^(?:sponsored|advertisement|ad)(?:\b|$)", re.I)


def _youtube_url(uri):
    if not isinstance(uri, str) or any(char.isspace() for char in uri):
        return None
    try:
        parsed = urlsplit(uri)
    except ValueError:
        return None
    if parsed.scheme == "https" and parsed.netloc.lower() in _HOSTS:
        return parsed
    return None


def _video_id(uri):
    parsed = _youtube_url(uri)
    if parsed is None or parsed.path != "/watch":
        return None
    ids = parse_qs(parsed.query, keep_blank_values=True).get("v", [])
    if len(ids) == 1 and _VIDEO_ID.fullmatch(ids[0]):
        return ids[0]
    return None


def _showing(node, atspi):
    states = node.getState()
    return states.contains(atspi.STATE_SHOWING) and states.contains(atspi.STATE_VISIBLE)


def _walk(node, descend, budget):
    if node is None:
        return
    if budget[0] <= 0:
        raise ValueError("Accessibility tree exceeds budget")
    budget[0] -= 1
    yield node
    if descend(node):
        for child in node:
            yield from _walk(child, descend, budget)


_BROWSERS = {
    "brave": {
        "brave",
        "brave browser",
        "brave web browser",
        "brave-browser",
        "brave-browser-stable",
        "brave-browser-beta",
        "brave-browser-nightly",
        "com.brave.browser",
    },
    "firefox": {"firefox", "firefox-esr", "mozilla firefox", "org.mozilla.firefox"},
    "chrome": {"chrome", "google chrome", "google-chrome", "google-chrome-stable", "com.google.chrome"},
    "chromium": {"chromium", "chromium-browser", "org.chromium.chromium"},
}
_DOCUMENT_ROLES = {"document web", "document frame"}
_URL_KEYS = {"docurl", "url", "uri", "documenturl", "documenturi"}


def _browser(name):
    return next(
        (key for key, values in _BROWSERS.items() if isinstance(name, str) and name.casefold().strip() in values), None
    )


def _window_metadata():
    try:
        result = subprocess.run(
            ["hyprctl", "activewindow", "-j"],
            capture_output=True,
            check=True,
            timeout=0.6,
            text=True,
        )
        window = json.loads(result.stdout)
        if isinstance(window, dict) and window.get("mapped") is not False and not window.get("hidden"):
            return window
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
    return None


def _browser_classes(classes):
    names = {_browser(name) for name in classes}
    names.discard(None)
    return next(iter(names)) if len(names) == 1 else None


def _window_browser(window):
    actual = _browser(window.get("class"))
    initial = _browser(window.get("initialClass"))
    if window.get("class") and actual is None:
        return None
    return actual if actual and initial in {None, actual} else initial if not window.get("class") else None


def _focus_key(window):
    if window is None or not _window_browser(window):
        return None
    pid, address = window.get("pid"), window.get("address")
    if type(pid) is int and pid > 1 and isinstance(address, str) and re.fullmatch(r"0x[0-9a-fA-F]+", address):
        return pid, address
    return None


def focus_key():
    """Return the focused browser identity when its compositor metadata is usable."""
    return _focus_key(_window_metadata())


def _pid(node):
    try:
        return node.get_process_id()
    except Exception:
        return None


def _attributes(values):
    if isinstance(values, dict):
        return list(values.items())
    return [tuple(value.split(":", 1)) for value in values if isinstance(value, str) and ":" in value]


def _document_urls(document):
    pairs = []
    for read in (lambda: document.queryDocument().getAttributes(), document.getAttributes):
        try:
            pairs.extend(_attributes(read()))
        except Exception:
            continue
    return [value for key, value in pairs if isinstance(key, str) and re.sub(r"[^a-z]", "", key.lower()) in _URL_KEYS]


class _Unavailable(RuntimeError):
    """The accessible browser origin is absent, with no conflicting data."""


def _active_browser(atspi, metadata):
    focused = _focus_key(metadata)
    active = []
    try:
        desktop = atspi.Registry.getDesktop(0)
    except Exception as exc:
        raise _Unavailable("Accessibility desktop unavailable") from exc
    for app in desktop:
        if app is None:
            continue
        for window in app:
            if window is not None and window.getState().contains(atspi.STATE_ACTIVE):
                active.append((app, window))
    if not active:
        raise _Unavailable("No accessible active window")
    if metadata and (metadata.get("class") or metadata.get("initialClass")) and not _window_browser(metadata):
        return None
    if focused:
        matches = [(app, window) for app, window in active if _pid(window) == focused[0]]
        if matches and all(_pid(window) is not None for _, window in active):
            active = matches
        elif any(_pid(window) not in {None, focused[0]} for _, window in active):
            return None
    if len(active) != 1:
        return None
    app, window = active[0]
    browser = _browser(app.name)
    if not browser:
        return None
    compositor_browser = _window_browser(metadata) if metadata else None
    if compositor_browser not in {None, browser} and not (
        focused and _pid(window) == focused[0] and {browser, compositor_browser} <= {"brave", "chromium", "chrome"}
    ):
        return None
    return app, window, focused, compositor_browser


def _active_document(atspi, channel=None, video_id=None):
    found = _active_browser(atspi, _window_metadata())
    if found is None:
        return None
    app, window, focused, compositor_browser = found

    def chrome(node):
        return node.getRoleName() not in _DOCUMENT_ROLES | {
            "page tab list",
            "entry",
            "text",
            "password text",
            "editable text",
        } and (node == window or node.getState().contains(atspi.STATE_VISIBLE))

    def roots():
        return [node for node in _walk(window, chrome, [2500]) if node.getRoleName() in _DOCUMENT_ROLES]

    known_roots = roots()
    if not known_roots and focused and compositor_browser and _pid(window) == focused[0]:
        try:
            from dictation import warm_renderer
        except ImportError:
            pass
        else:
            tab = _selected_browser_tab(window, atspi)

            def is_active():
                return (
                    focus_key() == focused
                    and _pid(window) == focused[0]
                    and window.getState().contains(atspi.STATE_ACTIVE)
                    and _selected_browser_tab(window, atspi) == tab
                )

            if not warm_renderer(
                app.name, window, focused[0], is_active=is_active, renderer_missing=lambda: not roots()
            ):
                return None
            known_roots = roots()
    documents = [node for node in known_roots if _showing(node, atspi)]
    if not documents:
        # A non-showing document may be a different tab. Its explicit
        # origin cannot prove foreground YouTube, and a title fallback could
        # otherwise conceal the conflicting document.
        if known_roots:
            return None
        raise _Unavailable("No accessible document")
    if len(documents) != 1:
        return None
    document = documents[0]
    urls = _document_urls(document)
    if not urls:
        raise _Unavailable("Document URL unavailable")
    if any(_youtube_url(url) is None for url in urls):
        return None
    if len(set(urls)) != 1 or (video_id is not None and any(_video_id(url) != video_id for url in urls)):
        return None
    if channel is not None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", channel):
            return None
        for url in urls:
            segments = _youtube_url(url).path.strip("/").split("/")
            if segments[0].lower() != "@" + channel.lower():
                return None
            if len(segments) > 2 or (len(segments) == 2 and segments[1] != "videos"):
                return None
    if focused and focus_key() != focused:
        return None
    return window, document


def foreground_youtube(channel: str | None = None) -> bool:
    """Whether the focused browser exposes an unambiguous YouTube document."""
    try:
        import pyatspi

        return _active_document(pyatspi, channel) is not None
    except (ImportError, _Unavailable):
        return channel is None and _hyprland_youtube()
    except Exception:
        return False


def youtube_window(classes: list[str], title: str) -> bool:
    """Recognize browser classes and exact YouTube title forms."""
    browser = _browser_classes(classes)
    suffixes = {
        "brave": r"(?: [—–-] Brave(?: Browser)?(?: \(Private\))?)?",
        "firefox": r"(?: [—–-] (?:Mozilla )?Firefox(?: Private Browsing)?)?",
        "chrome": r"(?: [—–-] Google Chrome(?: \(Incognito\))?)?",
        "chromium": r"(?: [—–-] Chromium(?: \(Incognito\))?)?",
    }
    return bool(
        browser
        and isinstance(title, str)
        and re.fullmatch(r"(?:\(\d+\) )?(?:.+ [—–-] )?YouTube" + suffixes[browser], title)
    )


def _hyprland_youtube():
    window = _window_metadata()
    return bool(
        window
        and _window_browser(window)
        and youtube_window([window.get(key) for key in ("class", "initialClass")], window.get("title", ""))
    )


def current_watch_id():
    """Read the exact current watch ID from a verified active YouTube document."""
    try:
        import pyatspi

        active = _active_document(pyatspi)
        if active is None:
            return None
        urls = _document_urls(active[1])
        ids = {_video_id(uri) for uri in urls}
        if len(ids) == 1 and _active_document(pyatspi) == active and _document_urls(active[1]) == urls:
            return next(iter(ids))
    except Exception:
        pass
    return None


class PageBinding(NamedTuple):
    window: object
    document: object
    uri: str
    tab: object | None


def same_tab(before, after):
    """Permit document replacement only with a stable browser-chrome tab."""
    if before.window != after.window:
        return False
    if before.tab is not None and after.tab is not None:
        return before.tab == after.tab
    return before.document == after.document


def _selected_browser_tab(window, atspi):
    """Use the selected browser tab in chrome, excluding tab lists inside a page."""
    selected = getattr(atspi, "STATE_SELECTED", None)
    if selected is None:
        return None

    def chrome(node):
        return node == window or (node.getRoleName() not in _DOCUMENT_ROLES | {"page tab"} and _showing(node, atspi))

    tabs = []
    for node in _walk(window, chrome, [2500]):
        if node.getRoleName() != "page tab list" or not _showing(node, atspi):
            continue
        tabs.extend(
            tab
            for tab in node
            if tab.getRoleName() == "page tab" and _showing(tab, atspi) and tab.getState().contains(selected)
        )
        if len(tabs) > 1:
            return None
    return tabs[0] if tabs else None


def _page_binding(active, atspi):
    window, document = active
    urls = _document_urls(document)
    if not urls or len(set(urls)) != 1 or _youtube_url(urls[0]) is None:
        return None
    return PageBinding(window, document, urls[0], _selected_browser_tab(window, atspi))


def page_key(focus):
    """Snapshot active browser document and tab identities for selection retries."""
    try:
        import pyatspi

        if not _stable_focus(focus):
            return None
        active = _active_document(pyatspi)
        if active is not None:
            binding = _page_binding(active, pyatspi)
            if (
                binding is not None
                and _active_document(pyatspi) == active
                and _page_binding(active, pyatspi) == binding
                and _stable_focus(focus)
            ):
                return binding
    except Exception:
        pass
    return None


def pending_tab_key(focus):
    """Identify the foreground browser tab while its document is unavailable."""
    try:
        import pyatspi

        if focus is None:
            return None
        found = _active_browser(pyatspi, _window_metadata())
        if found is not None:
            _, window, observed_focus, _ = found
            if observed_focus == focus and _pid(window) == focus[0]:
                tab = _selected_browser_tab(window, pyatspi)
                if tab is not None and _stable_focus(focus):
                    return window, tab
    except Exception:
        pass
    return None


_LOADING_CARDS = re.compile(
    r"(?:loading(?: (?:more )?(?:videos|results|recommendations))?|(?:videos|results) (?:are )?loading)[. …]*",
    re.I,
)


def listing_loading(binding, *, focus):
    """Recognize bounded, visible loading evidence only inside the bound grid."""
    try:
        import pyatspi

        active = _active_document(pyatspi)
        if (
            active is None
            or not _stable_focus(focus)
            or _page_binding(active, pyatspi) != binding
            or not _listing(active[1])
        ):
            return False
        _, document = active

        def descend(node):
            return node == document or (_showing(node, pyatspi) and node.getRoleName() not in _SKIP)

        for node in _walk(document, descend, [1200]):
            if node == document or not descend(node):
                continue
            role = node.getRoleName()
            attrs = dict(_attributes(node.getAttributes()))
            if attrs.get("aria-busy", "").casefold() == "true" and (
                role in {"main", "status bar", "status"} or "main" in attrs.get("xml-roles", "").split()
            ):
                return _stable_focus(focus) and _active_document(pyatspi) == active
            if (
                role not in {"status bar", "status", "progress bar"}
                and "status" not in attrs.get("xml-roles", "").split()
            ):
                continue
            if not _in_view(node, document, pyatspi):
                continue
            names = [node.name or ""]
            if not names[0]:
                names.extend(
                    child.name or ""
                    for child in node
                    if child.getRoleName() in {"text", "static", "label"} and _showing(child, pyatspi)
                )
            if any(_LOADING_CARDS.fullmatch(name.strip()) for name in names):
                return _stable_focus(focus) and _active_document(pyatspi) == active
    except Exception:
        pass
    return False


def _extent(node, document, atspi):
    # Wayland often omits desktop coordinates. Window coordinates preserve
    # the relative position of the document viewport and every visible card.
    for coord in ("WINDOW_COORDS", "DESKTOP_COORDS"):
        try:
            coords = getattr(atspi, coord)
            item = node.queryComponent().getExtents(coords)
            viewport = document.queryComponent().getExtents(coords)
            if min(item.width, item.height, viewport.width, viewport.height) <= 0:
                continue
            if (
                item.x < viewport.x + viewport.width
                and item.x + item.width > viewport.x
                and item.y < viewport.y + viewport.height
                and item.y + item.height > viewport.y
            ):
                return item
            return None
        except Exception:
            continue
    return None


def _in_view(node, document, atspi):
    return _extent(node, document, atspi) is not None


def _video_nodes(node, descend, budget):
    if node is None:
        return
    if budget[0] <= 0:
        raise ValueError("Accessibility tree exceeds budget")
    budget[0] -= 1
    yield node
    if not descend(node):
        return
    try:
        children = iter(node)
    except Exception:
        return
    while True:
        try:
            child = next(children)
        except (StopIteration, RuntimeError, AttributeError, TypeError):
            break
        yield from _video_nodes(child, descend, budget)


def _select_video(document, atspi, index, *, click=False, thumbnail=False):
    urls = [_youtube_url(uri) for uri in _document_urls(document)]
    special_page = any(
        url
        and url.path not in {"", "/", "/results", "/feed/subscriptions", "/feed/trending", "/feed/explore"}
        and not url.path.startswith("/@")
        for url in urls
    )

    def descend(node):
        if node == document:
            return True
        try:
            if not _showing(node, atspi) or node.getRoleName() in _SKIP:
                return False
            attributes = dict(_attributes(node.getAttributes()))
            if set(attributes.get("xml-roles", "").split()) & {"complementary", "navigation", "search"}:
                return False
            if attributes.get("id") in {"comments", "comment", "comment-thread-renderer", "replies"} or re.fullmatch(
                r"comments(?: section)?|replies", node.name or "", re.I
            ):
                return False
            return (
                not _AD.match(node.name or "")
                and not re.fullmatch(r"shorts(?: shelf)?", node.name or "", re.I)
                and not _AD.match(attributes.get("aria-label", ""))
                and not any(_CHANNEL_AD_MARKER.search(attributes.get(key, "")) for key in ("id", "class"))
            )
        except Exception:
            return False

    cards = {}
    for node in _video_nodes(document, descend, [6000]):
        try:
            if (
                click
                and node != document
                and _showing(node, atspi)
                and node.getRoleName() in {"alert", "dialog", "alert dialog"}
            ):
                raise SelectionChanged("A visible dialog blocks the video selection.")
            if node == document or node.getRoleName() != "link" or not descend(node):
                continue
            location = _extent(node, document, atspi)
            if location is None:
                continue
            video_id = _video_id(node.queryHyperlink().getURI(0))
            if not video_id:
                continue
            title = (node.name or "").strip()
            attributes = dict(_attributes(node.getAttributes()))
            if special_page and attributes.get("id") not in {"thumbnail", "video-title", "video-title-link"}:
                continue
            is_thumbnail = attributes.get("id") == "thumbnail" or title.casefold().startswith("thumbnail:")
            title_priority = (
                2 if attributes.get("id") in {"video-title", "video-title-link"} else 0 if is_thumbnail else 1
            )
            card = cards.setdefault(
                video_id,
                {"positions": [], "title": "", "title_priority": -1, "node": None, "rect": None, "thumbnails": []},
            )
            card["positions"].append((location.y, location.x, location.height))
            rect = (location.x, location.y, location.width, location.height)
            if is_thumbnail:
                card["thumbnails"].append((node, rect))
            if title and title_priority > card["title_priority"]:
                card["title"] = title
                card["title_priority"] = title_priority
                card["node"] = node
                card["rect"] = rect
        except SelectionChanged:
            raise
        except Exception:
            continue
    # Pair each distinct watch URL's visual thumbnail and title, then sort
    # cards by row and column. Small vertical offsets can occur within a row.
    remaining = sorted(
        ((min(card["positions"]), video_id, card["title"]) for video_id, card in cards.items() if card["title"]),
        key=lambda item: item[0],
    )
    ordered = []
    while remaining:
        anchor = remaining[0][0]
        tolerance = max(4, min(30, anchor[2] // 3))
        row = [item for item in remaining if item[0][0] <= anchor[0] + tolerance]
        remaining = [item for item in remaining if item[0][0] > anchor[0] + tolerance]
        ordered.extend(sorted(row, key=lambda item: (item[0][1], item[0][0])))
    if index <= len(ordered):
        _, video_id, title = ordered[index - 1]
        card = cards[video_id]
        if thumbnail:
            if len(card["thumbnails"]) != 1:
                return None
            node, rect = card["thumbnails"][0]
            return video_id, title, node, rect
        return (video_id, title, card["node"], card["rect"])
    return None


def _videos(document, atspi, index):
    selected = _select_video(document, atspi, index)
    return selected[:2] if selected else None


class SelectionChanged(RuntimeError):
    """A previously selected card or its active window can no longer be trusted."""


class ListingNotReady(SelectionChanged):
    """The verified named listing has no initial latest-sort/top evidence yet."""


def _listing(document, channel=None, search=None):
    urls = _document_urls(document)
    if not urls or (channel is not None and search is not None):
        return False
    return all(_listing_url(uri, channel, search) for uri in urls)


def _listing_url(uri, channel=None, search=None):
    url = _youtube_url(uri)
    if not url or (channel is not None and search is not None):
        return False
    if channel is not None:
        return bool(
            re.fullmatch(r"[A-Za-z0-9_.-]+", channel)
            and url.path.rstrip("/").casefold() == f"/@{channel}/videos".casefold()
            and not url.query
            and not url.fragment
        )
    if search is not None:
        return (
            url.path == "/results"
            and not url.fragment
            and parse_qs(url.query, keep_blank_values=True) == {"search_query": [search]}
        )
    return True


def binding_matches(binding, *, channel=None, search=None):
    """Match a fresh read-only page binding to the requested listing."""
    return isinstance(binding, PageBinding) and _listing_url(binding.uri, channel, search)


def binding_watch_id(binding):
    return _video_id(binding.uri) if isinstance(binding, PageBinding) else None


def listing_matches(*, channel=None, search=None):
    """Require an exact active YouTube listing; unnamed listings use known grid paths."""

    def matches(document):
        if not _listing(document, channel, search):
            return False
        if channel is not None or search is not None:
            return True
        for uri in _document_urls(document):
            url = _youtube_url(uri)
            if url.path in {"", "/", "/feed/subscriptions", "/feed/trending", "/feed/explore"}:
                if url.query or url.fragment:
                    return False
            elif url.path == "/results":
                query = parse_qs(url.query, keep_blank_values=True)
                if (
                    set(query) != {"search_query"}
                    or len(query["search_query"]) != 1
                    or not query["search_query"][0]
                    or url.fragment
                ):
                    return False
            elif not re.fullmatch(r"/@[A-Za-z0-9_.-]+/videos/?", url.path) or url.query or url.fragment:
                return False
        return True

    try:
        import pyatspi

        active = _active_document(pyatspi)
        return bool(active and matches(active[1]) and _active_document(pyatspi) == active and matches(active[1]))
    except Exception:
        return False


_CHANNEL_PATH = re.compile(r"/@([A-Za-z0-9][A-Za-z0-9_.-]{1,28}[A-Za-z0-9])(?:/videos)?/?\Z")
_CHANNEL_AD_MARKER = re.compile(r"(?:^|[-_\s])(?:ad|ads|advertisement|sponsored|promoted)(?:$|[-_\s])", re.I)
_CHANNEL_GENERIC_TITLE = re.compile(r"^(?:channel|channel icon|go to channel|visit channel|avatar|YouTube)$", re.I)


def _channel_handle(uri):
    # A URL must identify an exact, canonical-looking YouTube handle page.
    # Do not interpret redirects, URL parameters, fragments or encoded paths.
    if not isinstance(uri, str) or "?" in uri or "#" in uri or any(ord(char) < 32 or ord(char) == 127 for char in uri):
        return None
    parsed = _youtube_url(uri)
    if parsed is None or parsed.query or parsed.fragment:
        return None
    match = _CHANNEL_PATH.fullmatch(parsed.path)
    return match[1] if match else None


def _channel_title(value):
    if not isinstance(value, str):
        return None
    if any(unicodedata.category(char) in {"Cc", "Cf"} for char in value):
        return None
    value = " ".join(value.split())
    if not value or len(value) > 200 or _CHANNEL_GENERIC_TITLE.fullmatch(value) or _AD.match(value):
        return None
    return value


def _visible_channel_pairs(document, atspi, active_handle):
    def descend(node):
        if node == document:
            return True
        if not _showing(node, atspi) or node.getRoleName() in _SKIP:
            return False
        attributes = dict(_attributes(node.getAttributes()))
        if set(attributes.get("xml-roles", "").split()) & {"complementary", "navigation", "search"}:
            return False
        if attributes.get("id") in {"comments", "comment", "comment-thread-renderer", "replies"} or re.fullmatch(
            r"comments(?: section)?|replies", node.name or "", re.I
        ):
            return False
        return not _AD.match(node.name or "") and not any(
            _CHANNEL_AD_MARKER.search(attributes.get(key, "")) for key in ("id", "class", "aria-label")
        )

    pairs = []
    if active_handle:
        pairs.append((active_handle, active_handle))

    headings = set()
    for node in _walk(document, descend, [6000]):
        if node == document or not descend(node):
            continue
        role = node.getRoleName()
        if role in {"alert", "dialog", "alert dialog"} and _in_view(node, document, atspi):
            return []
        if role not in {"heading", "link"} or not _in_view(node, document, atspi):
            continue
        title = _channel_title(node.name)
        if title is None:
            continue
        if role == "heading":
            headings.add(title)
            continue
        states = node.getState()
        attributes = dict(_attributes(node.getAttributes()))
        if (
            not states.contains(atspi.STATE_ENABLED)
            or not states.contains(atspi.STATE_SENSITIVE)
            or attributes.get("aria-disabled", "").casefold() == "true"
            or "disabled" in attributes
            or attributes.get("target", "").casefold() not in {"", "_self"}
            or "download" in attributes
        ):
            continue
        handle = _channel_handle(node.queryHyperlink().getURI(0))
        if not handle:
            continue
        if title.startswith("@"):
            if title[1:].casefold() != handle.casefold():
                continue
            title = title[1:]
        pairs.append((title, handle))

    if active_handle:
        # The exact channel URL binds the handle. A matching, visible
        # heading and YouTube document title corroborate the display alias.
        name = getattr(document, "name", "")
        if isinstance(name, str) and (match := re.fullmatch(r"(.+) [—–-] YouTube", name)):
            title = _channel_title(match[1])
            if title in headings:
                pairs.append((title, active_handle))

    result = []
    seen = set()
    for title, handle in pairs:
        key = (title, handle.casefold())
        if key not in seen:
            seen.add(key)
            result.append((title, handle))
    return result


def visible_channels(*, focus, search=None) -> list[tuple[str, str]]:
    """Read visible channel names and their handles within the bound YouTube tab."""
    if search is not None and (not isinstance(search, str) or not search.strip()):
        return []
    try:
        import pyatspi

        if not _stable_focus(focus):
            return []
        active = _active_document(pyatspi)
        if active is None:
            return []
        window, document = active
        if focus is not None and _pid(window) != focus[0]:
            return []
        urls = _document_urls(document)
        if not urls or len(set(urls)) != 1 or any(_youtube_url(url) is None for url in urls):
            return []
        if search is not None and not _listing(document, search=search):
            return []
        active_handle = _channel_handle(urls[0])
        pairs = _visible_channel_pairs(document, pyatspi, active_handle)
        if (
            _stable_focus(focus)
            and _active_document(pyatspi) == active
            and _document_urls(document) == urls
            and (search is None or _listing(document, search=search))
            and _stable_focus(focus)
        ):
            return pairs
    except Exception:
        pass
    return []


def _latest_at_top(document, atspi):
    """Require visible evidence of the channel's latest sort and start of list."""
    try:
        return _latest_evidence(document, atspi)
    except Exception:
        return False


def latest_card_visibility(*, channel, focus, expected_page):
    """Read card availability without moving the verified Latest listing."""
    try:
        import pyatspi

        active = _active_document(pyatspi)
        if (
            active is None
            or not _stable_focus(focus)
            or _page_binding(active, pyatspi) != expected_page
            or not _listing(active[1], channel)
            or not _latest_at_top(active[1], pyatspi)
        ):
            return None
        selected = _select_video(active[1], pyatspi, 1, click=True)
        if (
            _active_document(pyatspi) != active
            or not _stable_focus(focus)
            or _page_binding(active, pyatspi) != expected_page
            or not _latest_at_top(active[1], pyatspi)
        ):
            return None
        return selected is not None
    except Exception:
        return None


_SORT_NAMES = {"latest", "newest", "most recent", "popular", "most popular", "oldest"}


def _sort_name(value):
    return " ".join(value.casefold().split()) if isinstance(value, str) else ""


def _collapsed_sort_combobox(tablist, document, atspi):
    """Read the unique visible selection from YouTube's channel sort tablist."""
    if "tablist" not in dict(_attributes(tablist.getAttributes())).get("xml-roles", "").split():
        return []
    choices = []
    for combo in tablist:
        if combo.getRoleName() != "combo box" or not _showing(combo, atspi) or not _in_view(combo, document, atspi):
            continue
        attrs = dict(_attributes(combo.getAttributes()))
        if "combobox" not in attrs.get("xml-roles", "").split():
            continue
        if any(_CHANNEL_AD_MARKER.search(attrs.get(key, "")) for key in ("id", "class", "aria-label")):
            return None
        state = combo.getState()
        expanded = getattr(atspi, "STATE_EXPANDED", None)
        if attrs.get("aria-expanded", "").casefold() == "true" or (expanded is not None and state.contains(expanded)):
            return None

        def descend(node, combo=combo):
            return node == combo or (
                _showing(node, atspi) and node.getRoleName() in {"section", "group", "panel", "static"}
            )

        labels = []
        for node in _walk(combo, descend, [100]):
            if node == combo or not _showing(node, atspi) or not _in_view(node, document, atspi):
                continue
            role = node.getRoleName()
            name = _sort_name(node.name)
            if role in {"list", "list box", "list item", "menu", "menu item", "dialog", "option"}:
                return None
            if role == "static" and name:
                if name not in _SORT_NAMES:
                    return None
                labels.append((name, _extent(node, document, atspi)))
        values = {
            value
            for label in (combo.name, attrs.get("aria-valuetext"), attrs.get("valuetext"), attrs.get("value"))
            if (value := _sort_name(label))
        }
        if any(value not in _SORT_NAMES | {"sort", "sort by", "sort order"} for value in values):
            return None
        values &= _SORT_NAMES
        if len(values) > 1 or len(labels) > 1 or not labels and not values:
            return None
        if labels and values and labels[0][0] not in values:
            return None
        choices.append(labels[0] if labels else (next(iter(values)), _extent(combo, document, atspi)))
    return choices


def _latest_evidence(document, atspi):
    selected = []
    headings = []
    scrollbars = []

    def descend(node):
        if node == document:
            return True
        if not _showing(node, atspi) or node.getRoleName() in _SKIP:
            return False
        attrs = dict(_attributes(node.getAttributes()))
        return not _AD.match(node.name or "") and not any(
            _CHANNEL_AD_MARKER.search(attrs.get(key, "")) for key in ("id", "class", "aria-label")
        )

    for node in _walk(document, descend, [6000]):
        if node == document or not descend(node):
            continue
        role = node.getRoleName()
        name = _sort_name(node.name)
        if role in {"alert", "dialog", "alert dialog"} and _in_view(node, document, atspi):
            return False
        if role == "heading" and name:
            rect = _extent(node, document, atspi)
            if rect is not None:
                headings.append(rect)
        if role == "scroll bar":
            state = node.getState()
            horizontal = getattr(atspi, "STATE_HORIZONTAL", None)
            if horizontal is not None and state.contains(horizontal):
                continue
            try:
                value = node.queryValue()
                scrollbars.append(value.currentValue == value.minimumValue)
            except Exception:
                return False
        if role == "page tab list":
            combos = _collapsed_sort_combobox(node, document, atspi)
            if combos is None:
                return False
            selected.extend(combos)
        if (
            role not in {"push button", "toggle button", "button", "radio button", "page tab"}
            or name not in _SORT_NAMES
        ):
            continue
        state = node.getState()
        attrs = dict(_attributes(node.getAttributes()))
        chosen = any(
            state.contains(flag)
            for key in ("STATE_SELECTED", "STATE_CHECKED", "STATE_PRESSED")
            if (flag := getattr(atspi, key, None)) is not None
        ) or any(attrs.get(key) == "true" for key in ("aria-selected", "aria-pressed", "aria-checked"))
        if chosen:
            selected.append((name, _extent(node, document, atspi)))
    if len(selected) != 1 or selected[0][0] not in {"latest", "newest", "most recent"} or selected[0][1] is None:
        return False
    latest_rect = selected[0][1]
    if scrollbars:
        return all(scrollbars)
    # Some web documents expose no accessible scrollbar. A visible channel
    # heading above the sort control supplies independent evidence that the
    # view still begins at the channel's video listing.
    return any(heading.y + heading.height <= latest_rect.y for heading in headings)


def _stable_focus(focus):
    # Outside Hyprland there is no compositor key, so the exact accessible
    # window/document identity is required by callers throughout selection.
    if focus is None:
        return not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE") and focus_key() is None
    return focus_key() == focus


def _link_action(node, atspi):
    state = node.getState()
    if not (_showing(node, atspi) and state.contains(atspi.STATE_ENABLED) and state.contains(atspi.STATE_SENSITIVE)):
        raise SelectionChanged("The selected video control is unavailable.")
    attrs = dict(_attributes(node.getAttributes()))
    if attrs.get("aria-disabled", "").casefold() == "true" or "disabled" in attrs:
        raise SelectionChanged("The selected video control is disabled.")
    if attrs.get("target", "").casefold() not in {"", "_self"} or "download" in attrs:
        raise SelectionChanged("The selected video link opens a different target or download.")
    try:
        actions = node.queryAction()
    except (NotImplementedError, AttributeError):
        return None
    eligible = [
        index for index in range(actions.nActions) if actions.getName(index).casefold() in {"click", "press", "jump"}
    ]
    if len(eligible) != 1:
        return None
    return actions, eligible[0]


# Only one direct click per dispatcher process. Keep its accessible window
# identity for confirmation on a desktop that has no compositor focus key.
_clicked_window = None


def click_visible_video(index=1, *, focus, channel=None, search=None, expected_page=None):
    """Activate the exact visible card once after a fresh scoped selection."""
    global _clicked_window
    _clicked_window = None
    if type(index) is not int or index < 1:
        return None
    if not _stable_focus(focus):
        raise SelectionChanged("The focused browser changed.")
    selected = None
    try:
        import pyatspi

        active = _active_document(pyatspi)
        if not _stable_focus(focus):
            raise SelectionChanged("The focused browser changed.")
        if active is None or not _listing(active[1], channel, search):
            if expected_page is not None:
                raise SelectionChanged("The active browser page changed.")
            return None
        window, document = active
        binding = _page_binding(active, pyatspi)
        if binding is None or (expected_page is not None and binding != expected_page):
            raise SelectionChanged("The active browser page changed.")
        if focus is not None and _pid(window) != focus[0]:
            raise SelectionChanged("Could not bind the accessible window to the compositor.")
        if channel is not None and not _latest_at_top(document, pyatspi):
            if (
                not _stable_focus(focus)
                or _active_document(pyatspi) != active
                or _page_binding(active, pyatspi) != binding
                or not _listing(document, channel, search)
            ):
                raise SelectionChanged("The active channel listing changed.")
            raise ListingNotReady("Could not confirm the channel is showing its latest videos from the top.")
        selected = _select_video(document, pyatspi, index, click=True)
        if not _stable_focus(focus):
            raise SelectionChanged("The focused browser changed.")
        if selected is None:
            return None
        video_id, title, node, rect = selected
        use_thumbnail = False
        if _link_action(node, pyatspi) is None:
            if not _stable_focus(focus):
                raise SelectionChanged("The focused browser changed.")
            # A browser may expose the title as a link without giving it an
            # action. Use its unique visible thumbnail only if it links to
            # the very same watch target and neither control was disabled.
            alternate = _select_video(document, pyatspi, index, click=True, thumbnail=True)
            if (
                alternate is None
                or alternate[:2] != selected[:2]
                or alternate[2] == node
                or _link_action(alternate[2], pyatspi) is None
            ):
                return None
            use_thumbnail = True
            selected = alternate
            video_id, title, node, rect = alternate
        current = _active_document(pyatspi)
        if (
            current != active
            or _page_binding(active, pyatspi) != binding
            or not _stable_focus(focus)
            or not _listing(document, channel, search)
            or (channel is not None and not _latest_at_top(document, pyatspi))
            or _select_video(document, pyatspi, index, click=True, thumbnail=use_thumbnail) != selected
        ):
            raise SelectionChanged("The visible video selection changed.")
        action = _link_action(node, pyatspi)
        if (
            action is None
            or _video_id(node.queryHyperlink().getURI(0)) != video_id
            or (location := _extent(node, document, pyatspi)) is None
            or (location.x, location.y, location.width, location.height) != rect
            or not _stable_focus(focus)
            or _active_document(pyatspi) != active
            or _page_binding(active, pyatspi) != binding
            or (channel is not None and not _latest_at_top(document, pyatspi))
        ):
            raise SelectionChanged("The visible video selection changed.")
        _clicked_window = (focus, video_id, binding)
        try:
            action[0].doAction(action[1])
        except Exception:
            # A transport error does not prove the click failed. Never retry.
            pass
        return video_id, title
    except SelectionChanged:
        raise
    except Exception as exc:
        if selected is not None:
            raise SelectionChanged("Could not revalidate the visible video selection.") from exc
        return None


def visible_video(index: int = 1, channel: str | None = None) -> tuple[str, str] | None:
    """Return the visually ordered visible video link, if trustworthy."""
    if type(index) is not int or index < 1:
        return None
    try:
        import pyatspi

        active = _active_document(pyatspi, channel)
        if active is None:
            return None
        window, document = active
        urls = _document_urls(document)
        focused = focus_key()
        result = _videos(document, pyatspi, index)
        current = _active_document(pyatspi, channel)
        if current == (window, document) and urls == _document_urls(document) and focused == focus_key():
            return result
    except Exception:
        # Optional desktop interfaces can disappear as windows change.
        pass
    return None


def _matching_playback(video_id, *, resume=False):
    """Return playback state for a unique matching player and optionally resume."""

    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        return False
    try:
        from gi.repository import Gio, GLib

        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

        def call(destination, path, interface, method, params=None):
            return bus.call_sync(
                destination,
                path,
                interface,
                method,
                params,
                None,
                Gio.DBusCallFlags.NONE,
                500,
                None,
            ).unpack()

        names = call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ListNames")[0]
        path = "/org/mpris/MediaPlayer2"
        interface = "org.mpris.MediaPlayer2.Player"
        properties = "org.freedesktop.DBus.Properties"

        def matching(name):
            data = call(name, path, properties, "GetAll", GLib.Variant("(s)", (interface,)))[0]
            uri = data.get("Metadata", {}).get("xesam:url", "")
            if not isinstance(uri, str) or _video_id(uri) != video_id:
                return None
            return data.get("PlaybackStatus"), data.get("CanPlay") is True

        players = []
        if sum(name.startswith("org.mpris.MediaPlayer2.") for name in names) > 12:
            return False
        for name in names:
            if name.startswith("org.mpris.MediaPlayer2."):
                if len(players) >= 2:
                    return False
                try:
                    if matching(name):
                        players.append(name)
                except GLib.Error:
                    continue
        if len(players) != 1:
            return None
        state = matching(players[0])
        if state is None:
            return None
        status, can_play = state
        if resume and status == "Paused" and can_play:
            call(players[0], path, interface, "Play")
            return "Resuming"
        return status
    except Exception:
        return False


def play_if_current(video_id: str) -> str | None:
    """Return Playing, Resuming (request sent), or None for an exact MPRIS match."""
    status = _matching_playback(video_id, resume=True)
    if status in {"Playing", "Resuming"}:
        return status
    return None


_PLAYER_NAMES = {"youtube video player", "video player"}
_PLAY_NAMES = {"play (k)", "play"}
_PAUSE_NAMES = {"pause (k)", "pause"}
_BLOCKED_PLAYER = re.compile(
    r"^(?:ad(?:vertisement)?(?:s)?\b|skip ad\b|sponsored\b|consent\b|"
    r"before you continue\b|sign in to confirm\b|video unavailable\b)",
    re.I,
)


class _ViewTransition(RuntimeError):
    """A still-bound player is repainting its display attributes."""


_PLAYER_ROLES = {"group", "panel", "section", "landmark", "region", "video", "generic container"}


def _fills_viewport(node, document, atspi):
    for coordinate in ("WINDOW_COORDS", "DESKTOP_COORDS"):
        try:
            coords = getattr(atspi, coordinate)
            player = node.queryComponent().getExtents(coords)
            viewport = document.queryComponent().getExtents(coords)
            if min(player.width, player.height, viewport.width, viewport.height) <= 0:
                continue
            x_tolerance = max(8, min(48, viewport.width * 0.04))
            y_tolerance = max(8, min(48, viewport.height * 0.04))
            return (
                abs(player.x - viewport.x) <= x_tolerance
                and abs(player.y - viewport.y) <= y_tolerance
                and abs((player.x + player.width) - (viewport.x + viewport.width)) <= x_tolerance
                and abs((player.y + player.height) - (viewport.y + viewport.height)) <= y_tolerance
            )
        except Exception:
            continue
    return False


def _watch_player(atspi, active, *, allow_fullscreen=False, transition_player=None):
    """Find an unambiguous main player on the exact watch document."""
    _, document = active

    def descend(node):
        return node == document or (
            _showing(node, atspi) and node.getRoleName() not in (_SKIP - {"tool bar", "complementary"})
        )

    players = []
    for node in _walk(document, descend, [6000]):
        if node == document or not _showing(node, atspi):
            continue
        role = node.getRoleName()
        if role in {"alert", "dialog", "alert dialog"} and _in_view(node, document, atspi):
            return None
        if role not in _PLAYER_ROLES or not _in_view(node, document, atspi):
            continue
        named = (node.name or "").strip().lower() in _PLAYER_NAMES
        if not named and not allow_fullscreen:
            continue
        attrs = dict(_attributes(node.getAttributes()))
        if named or attrs.get("id") == "movie_player":
            players.append((node, role, named, attrs))
    if len(players) != 1:
        return None

    player, role, named, attrs = players[0]
    if attrs.get("id") != "movie_player" or role not in _PLAYER_ROLES:
        return None
    classes = set(attrs.get("class", "").split())
    if {"ad-showing", "ad-interrupting"} & classes:
        return None
    for node in _walk(player, descend, [1500]):
        if (
            _showing(node, atspi)
            and _BLOCKED_PLAYER.match((node.name or "").strip())
            and _in_view(node, document, atspi)
        ):
            return None

    if not named:
        # Actual Chromium fullscreen may remove the accessible player
        # name. Only the verified watch's unique, viewport-filling
        # YouTube movie_player with its dedicated fullscreen class is
        # accepted for display control. Ordinary playback stays stricter.
        full = (
            allow_fullscreen
            and role in {"section", "landmark", "region"}
            and "ytp-fullscreen" in classes
            and _fills_viewport(player, document, atspi)
        )
        if not full:
            if transition_player is not None and player == transition_player:
                raise _ViewTransition("The bound player display is repainting.")
            return None
    return player, classes


def _watch_controls(atspi, active, player=None):
    """Find the main player's exposed play/pause toggle."""
    _, document = active
    found = _watch_player(atspi, active) if player is None else player
    if found is None:
        return None

    def descend(node):
        return _showing(node, atspi) and node.getRoleName() not in (_SKIP - {"tool bar", "complementary"})

    controls = []
    for node in _walk(found[0], descend, [1500]):
        if not _showing(node, atspi) or not _in_view(node, document, atspi):
            continue
        name = (node.name or "").strip()
        if _BLOCKED_PLAYER.match(name):
            return None
        if node.getRoleName() not in {"push button", "toggle button", "button"}:
            continue
        if name.lower() in _PLAY_NAMES | _PAUSE_NAMES:
            state = node.getState()
            if state.contains(atspi.STATE_ENABLED) and state.contains(atspi.STATE_SENSITIVE):
                controls.append(node)
    keyboard_controls = [control for control in controls if control.name.strip().lower() in {"play (k)", "pause (k)"}]
    if keyboard_controls:
        controls = keyboard_controls
    if len(controls) != 1:
        return None
    return controls[0]


def _watch_playback(video_id, *, resume, expected_window=None, focus=None, expected_page=None):
    """Confirm or request Play using only the exact focused watch document."""
    try:
        import pyatspi

        active = _active_document(pyatspi, video_id=video_id)
        if (
            active is None
            or (expected_window is not None and (active[0] != expected_window or not _stable_focus(focus)))
            or (expected_page is not None and _page_binding(active, pyatspi) != expected_page)
        ):
            return None
        player = _watch_player(pyatspi, active)
        if player is None:
            return None
        classes = player[1]
        if classes.intersection({"buffering-mode", "ad-showing", "ad-interrupting"}):
            return None
        stopped = classes.intersection({"unstarted-mode", "paused-mode", "ended-mode"})
        if "playing-mode" in classes and not stopped:
            return "Playing"
        control = _watch_controls(pyatspi, active, player)
        if control is None:
            return None
        if control.name.strip().lower() in _PAUSE_NAMES:
            return None if stopped else "Playing"
        if not resume:
            return "Paused"
        current = _active_document(pyatspi, video_id=video_id)
        if (
            current != active
            or _watch_controls(pyatspi, current) != control
            or (expected_window is not None and not _stable_focus(focus))
            or (expected_page is not None and _page_binding(active, pyatspi) != expected_page)
        ):
            return None
        if control.name.strip().lower() not in _PLAY_NAMES:
            return None
        actions = control.queryAction()
        for index in range(actions.nActions):
            if actions.getName(index).lower() in {"click", "press"}:
                # An action may succeed asynchronously even if its return value is false.
                try:
                    actions.doAction(index)
                except Exception:
                    pass
                return "Resuming"
    except Exception:
        return None
    return None


_VIEW_LABELS = {
    "fullscreen": {
        "full screen": False,
        "fullscreen": False,
        "exit full screen": True,
        "exit fullscreen": True,
    },
    "theater": {
        "theater mode": False,
        "theatre mode": False,
        "default view": True,
        "exit theater mode": True,
        "exit theatre mode": True,
    },
}


def _view_label(name, mode):
    shortcut = "f" if mode == "fullscreen" else "t"
    normalized = " ".join((name or "").casefold().split())
    normalized = re.sub(rf"\s*\(\s*{shortcut}\s*\)$", "", normalized)
    return _VIEW_LABELS[mode].get(normalized)


def _view_snapshot(atspi, mode, focus, video_id=None, *, expected_active=None, transition_player=None):
    if not _stable_focus(focus):
        raise SelectionChanged("The focused browser changed.")
    active = _active_document(atspi, video_id=video_id)
    if (
        active is None
        or (focus is not None and _pid(active[0]) != focus[0])
        or (expected_active is not None and active != expected_active)
    ):
        raise SelectionChanged("The focused watch page changed.")
    _, document = active
    urls = _document_urls(document)
    ids = {_video_id(uri) for uri in urls}
    if len(ids) != 1 or None in ids or (video_id is not None and ids != {video_id}):
        raise SelectionChanged("The focused watch page changed.")
    player = _watch_player(atspi, active, allow_fullscreen=True, transition_player=transition_player)
    if player is None:
        raise SelectionChanged("The main YouTube player is unavailable or blocked.")
    node, classes = player
    controls = []

    def descend(child):
        return _showing(child, atspi) and child.getRoleName() not in (_SKIP - {"tool bar", "complementary"})

    for child in _walk(node, descend, [1500]):
        if (
            child.getRoleName() in {"push button", "toggle button", "button"}
            and _showing(child, atspi)
            and _in_view(child, document, atspi)
        ):
            state = _view_label(child.name, mode)
            if state is None:
                continue
            flags = child.getState()
            attrs = dict(_attributes(child.getAttributes()))
            if (
                not flags.contains(atspi.STATE_ENABLED)
                or not flags.contains(atspi.STATE_SENSITIVE)
                or attrs.get("aria-disabled", "").casefold() == "true"
                or "disabled" in attrs
            ):
                raise SelectionChanged("The display control is disabled.")
            controls.append((child, state))
    if len(controls) > 1:
        raise SelectionChanged("The display control is ambiguous.")
    control, state = controls[0] if controls else (None, None)
    # YouTube's movie_player uses ytp-fullscreen for its own fullscreen,
    # distinct from the browser's fullscreen. Theater mode is determined
    # by the inverse button label; ytp-big-mode alone is ambiguous.
    if mode == "fullscreen" and "ytp-fullscreen" in classes:
        if state is False:
            if transition_player is not None and node == transition_player:
                raise _ViewTransition("The bound player display is repainting.")
            raise SelectionChanged("The display control and player state disagree.")
        state = True
    if (
        not _stable_focus(focus)
        or _active_document(atspi, video_id=next(iter(ids))) != active
        or _document_urls(document) != urls
    ):
        raise SelectionChanged("The focused watch page changed.")
    return active, next(iter(ids)), node, control, state


def player_view_state(mode, *, focus, video_id):
    """Read a verified display setting for the exact focused watch page."""
    if mode not in _VIEW_LABELS or not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        return None
    try:
        import pyatspi

        return _view_snapshot(pyatspi, mode, focus, video_id)[4]
    except Exception:
        return None


def set_player_view(mode, enabled, *, focus, video_id=None, expected_page=None):
    """Set the focused YouTube player's display mode with at most one action."""
    if mode not in _VIEW_LABELS or type(enabled) is not bool:
        return "blocked"
    if video_id is not None and (not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id)):
        return "blocked"
    attempted = False
    try:
        import pyatspi

        initial = _view_snapshot(pyatspi, mode, focus, video_id)
        active, video_id, player, control, state = initial
        if expected_page is not None and _page_binding(active, pyatspi) != expected_page:
            return "blocked"
        if state is enabled:
            return "already"
        if control is None:
            return "unavailable"
        try:
            actions = control.queryAction()
            indices = [
                index for index in range(actions.nActions) if actions.getName(index).casefold() in {"click", "press"}
            ]
        except (NotImplementedError, AttributeError):
            return "unavailable"
        if len(indices) != 1:
            return "unavailable" if not indices else "blocked"
        # Revalidate the specific action on the unchanged, currently
        # focused button immediately before the only possible mutation.
        actions = control.queryAction()
        current_indices = [
            index for index in range(actions.nActions) if actions.getName(index).casefold() in {"click", "press"}
        ]
        if (
            current_indices != indices
            or _view_snapshot(pyatspi, mode, focus, video_id) != initial
            or (expected_page is not None and _page_binding(active, pyatspi) != expected_page)
        ):
            return "blocked"
        attempted = True
        try:
            actions.doAction(indices[0])
        except Exception:
            # A failed transport reply is not proof that no action occurred.
            pass
        for attempt in range(8):
            if attempt:
                time.sleep(0.2)
            try:
                actual = _view_snapshot(
                    pyatspi, mode, focus, video_id, expected_active=active, transition_player=player
                )
            except _ViewTransition:
                if (
                    not _stable_focus(focus)
                    or _active_document(pyatspi, video_id=video_id) != active
                    or {_video_id(uri) for uri in _document_urls(active[1])} != {video_id}
                ):
                    return "unconfirmed"
                continue
            if actual[0] != active or actual[2] != player:
                return "unconfirmed"
            if actual[4] is enabled:
                return "changed"
    except (ImportError, _Unavailable):
        return "unconfirmed" if attempted else "blocked"
    except Exception:
        return "unconfirmed" if attempted else "blocked"
    return "unconfirmed"


def confirm_clicked_navigation(video_id, *, focus, timeout=10, expected_page=None):
    """Confirm the exact target watch page without requesting playback."""
    return _confirm_clicked(
        video_id, focus=focus, timeout=timeout, require_playback=False, allow_resume=False, expected_page=expected_page
    )


def confirm_clicked_video(video_id, *, focus, timeout=10, allow_resume=True, expected_page=None):
    """Confirm the target watch page and its main player within the bound window."""
    return _confirm_clicked(
        video_id,
        focus=focus,
        timeout=timeout,
        require_playback=True,
        allow_resume=allow_resume,
        expected_page=expected_page,
    )


def _confirm_clicked(video_id, *, focus, timeout, require_playback, allow_resume, expected_page=None):
    global _clicked_window
    binding, _clicked_window = _clicked_window, None
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id) or not _stable_focus(focus):
        return False
    if binding and binding[:2] != (focus, video_id):
        return False
    if binding is None and focus is None:
        return False
    original = binding[2] if binding else expected_page
    expected_window = original.window if original is not None else None
    try:
        import pyatspi

        deadline = time.monotonic() + max(0, min(timeout, 15))
        paused_since = None
        resumed = not allow_resume
        while time.monotonic() < deadline:
            if not _stable_focus(focus):
                return False
            try:
                active = _active_document(pyatspi)
            except _Unavailable:
                # The newly navigated document may briefly be unavailable.
                # A compositor key binds the original window throughout.
                if focus is None:
                    return False
                paused_since = None
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                continue
            if active is None:
                return False
            if expected_window is None:
                expected_window = active[0]
            if active[0] != expected_window or (focus is not None and _pid(active[0]) != focus[0]):
                return False
            current = None
            if original is not None:
                current = _page_binding(active, pyatspi)
                if current is None or not same_tab(original, current):
                    return False
            if _listing(active[1]) and all(_video_id(uri) == video_id for uri in _document_urls(active[1])):

                def still_bound(*, expected_active=active, expected_page=current):
                    return (
                        _active_document(pyatspi, video_id=video_id) == expected_active
                        and (expected_page is None or _page_binding(expected_active, pyatspi) == expected_page)
                        and _stable_focus(focus)
                    )

                if not require_playback:
                    return still_bound()
                can_resume = not resumed and paused_since is not None and time.monotonic() - paused_since >= 0.6
                match = {"expected_page": current} if original is not None else {}
                status = _watch_playback(
                    video_id, resume=can_resume, expected_window=expected_window, focus=focus, **match
                )
                if not _stable_focus(focus):
                    return False
                if status == "Playing":
                    return still_bound()
                if status == "Resuming":
                    resumed = True
                if status == "Paused":
                    paused_since = paused_since if paused_since is not None else time.monotonic()
                else:
                    paused_since = None
            else:
                if original is not None and current.uri != original.uri:
                    return False
                paused_since = None
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    except Exception:
        return False
    return False


def ensure_playback(video_id: str, timeout: float = 30, *, already_resumed: bool = False) -> bool:
    """Confirm a newly opened target plays, requesting resume at most once."""
    if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
        return False
    deadline = time.monotonic() + max(0, min(timeout, 30))
    resumed = already_resumed
    while time.monotonic() < deadline:
        status = _matching_playback(video_id, resume=not resumed)
        if status == "Playing":
            return True
        if status == "Resuming":
            resumed = True
        watch_status = _watch_playback(video_id, resume=not resumed)
        if watch_status == "Playing":
            return True
        if watch_status == "Resuming":
            resumed = True
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))
    return False


def _main(argv):
    if len(argv) not in {3, 4, 6} or argv[0] != "--check-youtube-focus":
        return 1
    if not re.fullmatch(r"[1-9][0-9]{0,9}", argv[1]) or not re.fullmatch(r"0x[0-9a-fA-F]+", argv[2]):
        return 1
    expected = (int(argv[1]), argv[2])
    try:
        if focus_key() != expected:
            return 1
        if len(argv) == 6:
            video_id, mode, desired = argv[3:]
            if not _VIDEO_ID.fullmatch(video_id) or mode not in _VIEW_LABELS or desired not in {"on", "off"}:
                return 1
            if player_view_state(mode, focus=expected, video_id=video_id) is not (desired == "off"):
                return 1
        elif len(argv) == 4:
            video_id = argv[3]
            if not _VIDEO_ID.fullmatch(video_id):
                return 1
            import pyatspi

            active = _active_document(pyatspi, video_id=video_id)
            if (
                active is None
                or _pid(active[0]) != expected[0]
                or {_video_id(uri) for uri in _document_urls(active[1])} != {video_id}
                or _watch_player(pyatspi, active) is None
                or _active_document(pyatspi, video_id=video_id) != active
            ):
                return 1
        elif not foreground_youtube():
            return 1
        return 0 if focus_key() == expected else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
