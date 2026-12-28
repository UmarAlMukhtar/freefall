"""Navigate a verified visible YouTube channel using its accessible links."""

from __future__ import annotations

import re
import time

import youtube_view as view


class _Blocked(RuntimeError):
    pass


_ATTEMPT_SECONDS = 4
_POLL_SECONDS = 0.2


def _bound(atspi, focus, *, search=None, expected_window=None):
    if not view._stable_focus(focus):
        raise _Blocked("Browser focus changed")
    active = view._active_document(atspi)
    if active is None:
        if expected_window is not None:
            raise _Blocked("Browser document changed")
        return None
    window, document = active
    urls = view._document_urls(document)
    if (
        (focus is not None and view._pid(window) != focus[0])
        or (expected_window is not None and window != expected_window)
        or not urls
        or len(set(urls)) != 1
        or any(view._youtube_url(uri) is None for uri in urls)
        or (search is not None and not view._listing(document, search=search))
        or not view._stable_focus(focus)
    ):
        raise _Blocked("Browser document changed")
    return window, document, urls[0]


def _channel_path(uri, handle):
    actual = view._channel_handle(uri)
    if actual is None or actual.casefold() != handle.casefold():
        return None
    path = view._youtube_url(uri).path.rstrip("/")
    return "videos" if path.casefold().endswith("/videos") else "home"


def _visible_link(document, atspi, handle, *, videos_only=False):
    def descend(node):
        if node == document:
            return True
        if not view._showing(node, atspi):
            return False
        role = node.getRoleName()
        # Channel's real Videos tab is often in a navigation list. Only an
        # already bound channel document may use this narrow exception.
        if role in view._SKIP and not (role == "navigation" and videos_only):
            return False
        attributes = dict(view._attributes(node.getAttributes()))
        if set(attributes.get("xml-roles", "").split()) & {"complementary", "search"}:
            return False
        if not videos_only and "navigation" in attributes.get("xml-roles", "").split():
            return False
        if attributes.get("id") in {"comments", "comment", "comment-thread-renderer", "replies"} or re.fullmatch(
            r"comments(?: section)?|replies", node.name or "", re.I
        ):
            return False
        return not view._AD.match(node.name or "") and not any(
            view._CHANNEL_AD_MARKER.search(attributes.get(key, "")) for key in ("id", "class", "aria-label")
        )

    # A showing dialog blocks navigation even if its ancestry would
    # otherwise be excluded from ordinary link discovery.
    for node in view._walk(document, lambda node: node == document or view._showing(node, atspi), [6000]):
        if (
            node != document
            and view._showing(node, atspi)
            and node.getRoleName() in {"alert", "dialog", "alert dialog"}
            and view._in_view(node, document, atspi)
        ):
            raise _Blocked("A visible dialog blocks channel navigation")

    choices = []
    for node in view._walk(document, descend, [6000]):
        if node == document or not descend(node):
            continue
        role = node.getRoleName()
        if role != "link":
            continue
        rect = view._extent(node, document, atspi)
        if rect is None:
            continue
        try:
            uri = node.queryHyperlink().getURI(0)
        except Exception:
            continue
        path = _channel_path(uri, handle)
        if path is None or (videos_only and path != "videos"):
            continue
        title = view._channel_title(node.name)
        if title is None or (title.startswith("@") and title[1:].casefold() != handle.casefold()):
            continue
        # A direct video tab must be the user's target channel Videos link,
        # not a generic related-channel or unrelated navigation control.
        if videos_only and (node.name or "").strip().casefold() != "videos":
            continue
        try:
            action = view._link_action(node, atspi)
        except view.SelectionChanged as exc:
            raise _Blocked("Matching channel link is unsafe") from exc
        if action is None:
            continue
        geometry = (rect.x, rect.y, rect.width, rect.height)
        choices.append((path, uri, node, geometry, action[1]))
    if not choices:
        return None
    # Multiple visible anchors can represent the same channel (avatar and
    # name). Prefer a direct Videos URL, then choose the earliest visible
    # anchor deterministically. No alternate handle or route is activated.
    choices.sort(key=lambda item: (item[0] != "videos", item[3][1], item[3][0]))
    return choices[0]


def _activate(atspi, focus, snapshot, handle, *, search=None, videos_only=False):
    window, document, _ = snapshot
    selected = _visible_link(document, atspi, handle, videos_only=videos_only)
    if selected is None:
        if _bound(atspi, focus, search=search, expected_window=window) != snapshot:
            raise _Blocked("Browser document changed during channel discovery")
        return None
    if (
        _bound(atspi, focus, search=search, expected_window=window) != snapshot
        or _visible_link(document, atspi, handle, videos_only=videos_only) != selected
    ):
        raise _Blocked("Visible channel link changed")
    path, uri, node, geometry, action_index = selected
    action = view._link_action(node, atspi)
    rect = view._extent(node, document, atspi)
    if (
        action is None
        or action[1] != action_index
        or node.queryHyperlink().getURI(0) != uri
        or rect is None
        or (rect.x, rect.y, rect.width, rect.height) != geometry
        or _bound(atspi, focus, search=search, expected_window=window) != snapshot
    ):
        raise _Blocked("Visible channel link changed")
    try:
        action[0].doAction(action_index)
    except Exception:
        # A transport exception cannot prove the action was not applied.
        pass
    return path


def _confirm(atspi, focus, window, handle, expected_path, previous_uri):
    deadline = time.monotonic() + _ATTEMPT_SECONDS
    for _ in range(int(_ATTEMPT_SECONDS / _POLL_SECONDS) + 1):
        if not view._stable_focus(focus):
            raise _Blocked("Browser focus changed")
        try:
            snapshot = _bound(atspi, focus, expected_window=window)
        except view._Unavailable:
            snapshot = None
        if snapshot is not None:
            uri = snapshot[2]
            path = _channel_path(uri, handle)
            if path == "videos" or (expected_path == "home" and path == "home"):
                if _bound(atspi, focus, expected_window=window) == snapshot:
                    return snapshot
            elif uri != previous_uri:
                raise _Blocked("Unexpected channel navigation")
        if time.monotonic() >= deadline:
            break
        time.sleep(_POLL_SECONDS)
    raise _Blocked("Channel navigation could not be confirmed")


def open_visible_channel(handle, *, focus, search=None):
    """Open the exact channel's Videos page using at most two verified link activations."""
    if not isinstance(handle, str) or view._channel_handle("https://youtube.com/@" + handle) != handle:
        return "blocked"
    if search is not None and (not isinstance(search, str) or not search.strip()):
        return "blocked"
    attempted = False
    try:
        import pyatspi

        snapshot = _bound(pyatspi, focus, search=search)
        if snapshot is None:
            return "absent"
        window, _, uri = snapshot
        current_path = _channel_path(uri, handle)
        if current_path == "videos":
            return "opened" if _bound(pyatspi, focus, expected_window=window) == snapshot else "blocked"
        if current_path != "home":
            path = _activate(pyatspi, focus, snapshot, handle, search=search)
            if path is None:
                return "absent"
            attempted = True
            snapshot = _confirm(pyatspi, focus, window, handle, path, uri)
            if _channel_path(snapshot[2], handle) == "videos":
                return "opened"
        # Either the user was already on their channel, or the first
        # activation confirmed it. Require an exact visible Videos link.
        # A freshly navigated SPA can publish the channel URL before its
        # tab row appears. Wait only while the same bound channel is active.
        if attempted:
            deadline = time.monotonic() + _ATTEMPT_SECONDS
            for _ in range(int(_ATTEMPT_SECONDS / _POLL_SECONDS) + 1):
                current = _bound(pyatspi, focus, expected_window=window)
                if current[2] != snapshot[2] or _channel_path(current[2], handle) != "home":
                    raise _Blocked("Channel changed before Videos navigation")
                if _activate(pyatspi, focus, current, handle, videos_only=True) is not None:
                    _confirm(pyatspi, focus, window, handle, "videos", current[2])
                    return "opened"
                if time.monotonic() >= deadline:
                    break
                time.sleep(_POLL_SECONDS)
            return "blocked"
        if _activate(pyatspi, focus, snapshot, handle, videos_only=True) is None:
            return "absent"
        attempted = True
        _confirm(pyatspi, focus, window, handle, "videos", snapshot[2])
        return "opened"
    except ImportError:
        return "blocked" if attempted else "absent"
    except view._Unavailable:
        return "blocked" if attempted else "absent"
    except Exception:
        return "blocked"
