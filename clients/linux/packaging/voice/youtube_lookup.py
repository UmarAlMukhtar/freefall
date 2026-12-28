"""Resolve public YouTube video metadata without cookies or media downloads."""

import json
import re
import time
import zlib
from http.client import HTTPException
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

_ORIGIN = "https://www.youtube.com"
_LINUS_CHANNEL = "UCXuqSBlHAE6Xw-yeJA0Tunw"
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_INITIAL_DATA = re.compile(r'\b(?:var\s+ytInitialData|window\["ytInitialData"\])\s*=\s*')
_TIMEOUT = 5
_MAX_BYTES = 4 * 1024 * 1024


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect to a consent, sign-in or other page is a failed lookup.
        return None


def _fetch(url):
    """Read only a bounded public HTML response, then decode its initial JSON."""
    request = Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip",
        },
    )
    deadline = time.monotonic() + _TIMEOUT
    try:
        with build_opener(_NoRedirects()).open(request, timeout=_TIMEOUT) as response:
            body = bytearray()
            while len(body) <= _MAX_BYTES and time.monotonic() < deadline:
                chunk = response.read1(65536)
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) > _MAX_BYTES or time.monotonic() >= deadline:
                return None
            if response.headers.get("Content-Encoding", "").lower() == "gzip":
                body = zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(body, _MAX_BYTES + 1)
                if len(body) > _MAX_BYTES:
                    return None
        html = body.decode("utf-8")
        match = _INITIAL_DATA.search(html)
        if match:
            data, _ = json.JSONDecoder().raw_decode(html, match.end())
            if isinstance(data, dict):
                return data
    except (OSError, URLError, HTTPException, ValueError, RecursionError, zlib.error):
        pass
    return None


def _path(data, *keys):
    for key in keys:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _items(value):
    return value if isinstance(value, list) else []


def _title(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        simple = value.get("simpleText") or value.get("content")
        if isinstance(simple, str):
            return simple.strip()
        return "".join(
            run["text"]
            for run in _items(value.get("runs"))
            if isinstance(run, dict) and isinstance(run.get("text"), str)
        ).strip()
    return ""


def _video(renderer):
    if not isinstance(renderer, dict):
        return None
    video_id = renderer.get("videoId")
    title = _title(renderer.get("title"))
    if isinstance(video_id, str) and _VIDEO_ID.fullmatch(video_id) and title:
        return video_id, title
    return None


def _regular_video(renderer):
    video = _video(renderer)
    if video is None or renderer.get("upcomingEventData"):
        return None
    endpoint = renderer.get("navigationEndpoint")
    if _path(endpoint, "reelWatchEndpoint"):
        return None
    for overlay in _items(renderer.get("thumbnailOverlays")):
        style = _path(overlay, "thumbnailOverlayTimeStatusRenderer", "style")
        if style in {"LIVE", "UPCOMING", "SHORTS"}:
            return None
    for badge in _items(renderer.get("badges")):
        style = _path(badge, "metadataBadgeRenderer", "style")
        label = _path(badge, "metadataBadgeRenderer", "label")
        if style in {"BADGE_STYLE_TYPE_MEMBERS_ONLY", "BADGE_STYLE_TYPE_LIVE_NOW"}:
            return None
        if isinstance(label, str) and ("members only" in label.lower() or "upcoming" in label.lower()):
            return None
    return video


def _lockup_video(lockup):
    if _path(lockup, "contentType") != "LOCKUP_CONTENT_TYPE_VIDEO":
        return None
    video_id = lockup.get("contentId")
    metadata = _path(lockup, "metadata", "lockupMetadataViewModel")
    title = _title(_path(metadata, "title"))
    for row in _items(_path(metadata, "contentMetadataViewModel", "metadataRows")):
        for badge in _items(_path(row, "badges")):
            style = _path(badge, "badgeViewModel", "badgeStyle")
            if style in {"BADGE_MEMBERS_ONLY", "BADGE_LIVE", "BADGE_UPCOMING"}:
                return None
    if isinstance(video_id, str) and _VIDEO_ID.fullmatch(video_id) and title:
        return video_id, title
    return None


def _latest_video(data, *, require_channel_id=False):
    channel_id = _path(data, "metadata", "channelMetadataRenderer", "externalId")
    if channel_id != _LINUS_CHANNEL and (require_channel_id or channel_id is not None):
        return None
    tabs = _path(data, "contents", "twoColumnBrowseResultsRenderer", "tabs")
    for tab in _items(tabs):
        renderer = _path(tab, "tabRenderer")
        if not isinstance(renderer, dict) or not renderer.get("selected"):
            continue
        grid = _path(renderer, "content", "richGridRenderer", "contents")
        for item in _items(grid):
            content = _path(item, "richItemRenderer", "content")
            video = _lockup_video(_path(content, "lockupViewModel")) or _regular_video(_path(content, "videoRenderer"))
            if video:
                return video
    return None


def latest(handle: str = "LinusTechTips") -> tuple[str, str] | None:
    """Return the latest public regular upload from the known Linus Tech Tips channel."""
    if handle.strip().lstrip("@").lower() != "linustechtips":
        return None
    video = _latest_video(_fetch(f"{_ORIGIN}/channel/{_LINUS_CHANNEL}/videos"))
    if video is not None:
        return video
    # One independent request, with the same per-request timeout. The handle
    # can change owners, so also require the expected immutable channel ID.
    return _latest_video(_fetch(f"{_ORIGIN}/@LinusTechTips/videos"), require_channel_id=True)


def search(query: str, index: int = 1) -> tuple[str, str] | None:
    """Return a one-based regular organic video result from YouTube search."""
    query = query.strip()
    if not query or index < 1:
        return None
    data = _fetch(f"{_ORIGIN}/results?{urlencode({'search_query': query})}")
    sections = _path(
        data, "contents", "twoColumnSearchResultsRenderer", "primaryContents", "sectionListRenderer", "contents"
    )
    seen = set()
    for section in _items(sections):
        for item in _items(_path(section, "itemSectionRenderer", "contents")):
            video = _regular_video(_path(item, "videoRenderer"))
            if video and video[0] not in seen:
                seen.add(video[0])
                if len(seen) == index:
                    return video
    return None
