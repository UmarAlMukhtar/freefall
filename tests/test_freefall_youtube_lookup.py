"""Offline fixtures for public YouTube video lookups."""

import sys
from pathlib import Path

VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
import youtube_lookup  # noqa: E402


def test_latest_skips_member_upload_and_shorts(monkeypatch):
    def lockup(video_id, title, content_type="VIDEO", badge=None):
        return {
            "richItemRenderer": {
                "content": {
                    "lockupViewModel": {
                        "contentId": video_id,
                        "contentType": f"LOCKUP_CONTENT_TYPE_{content_type}",
                        "metadata": {
                            "lockupMetadataViewModel": {
                                "title": {"content": title},
                                "contentMetadataViewModel": {
                                    "metadataRows": [{"badges": [{"badgeViewModel": {"badgeStyle": badge}}]}]
                                },
                            }
                        },
                    }
                }
            }
        }

    data = {
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "selected": True,
                            "content": {
                                "richGridRenderer": {
                                    "contents": [
                                        lockup("aaaaaaaaaaa", "Members", badge="BADGE_MEMBERS_ONLY"),
                                        lockup("bbbbbbbbbbb", "Short", "SHORT"),
                                        lockup("ccccccccccc", "Latest public video"),
                                        lockup("ddddddddddd", "Older video"),
                                    ]
                                }
                            },
                        }
                    }
                ]
            }
        }
    }

    def fetch(url):
        assert url == "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/videos"
        return data

    monkeypatch.setattr(youtube_lookup, "_fetch", fetch)
    assert youtube_lookup.latest() == ("ccccccccccc", "Latest public video")
    assert youtube_lookup.latest("untrusted/path") is None


def test_search_organic_one_based(monkeypatch):
    def video(video_id, title):
        return {"videoRenderer": {"videoId": video_id, "title": {"runs": [{"text": title}]}}}

    data = {
        "contents": {
            "twoColumnSearchResultsRenderer": {
                "primaryContents": {
                    "sectionListRenderer": {
                        "contents": [
                            {
                                "itemSectionRenderer": {
                                    "contents": [
                                        {"adSlotRenderer": video("aaaaaaaaaaa", "Ad")},
                                        {"shelfRenderer": video("bbbbbbbbbbb", "Nested result")},
                                        video("not-an-id", "Invalid result"),
                                        video("ccccccccccc", "First"),
                                        video("ccccccccccc", "Duplicate"),
                                        video("ddddddddddd", "Second"),
                                    ]
                                }
                            }
                        ]
                    }
                }
            }
        }
    }

    def fetch(url):
        assert url == "https://www.youtube.com/results?search_query=cats+%26+dogs"
        return data

    monkeypatch.setattr(youtube_lookup, "_fetch", fetch)
    assert youtube_lookup.search("cats & dogs") == ("ccccccccccc", "First")
    assert youtube_lookup.search("cats & dogs", 2) == ("ddddddddddd", "Second")
    assert youtube_lookup.search("cats & dogs", 3) is None
    assert youtube_lookup.search("cats & dogs", 0) is None


def test_lookup_fails_closed_on_missing_data(monkeypatch):
    monkeypatch.setattr(youtube_lookup, "_fetch", lambda url: None)
    assert youtube_lookup.latest() is None
    assert youtube_lookup.search("cats") is None


def test_latest_retries_verified_handle(monkeypatch):
    data = {
        "metadata": {"channelMetadataRenderer": {"externalId": youtube_lookup._LINUS_CHANNEL}},
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "selected": True,
                            "content": {
                                "richGridRenderer": {
                                    "contents": [
                                        {
                                            "richItemRenderer": {
                                                "content": {
                                                    "videoRenderer": {
                                                        "videoId": "aaaaaaaaaaa",
                                                        "title": {"simpleText": "Public video"},
                                                    }
                                                }
                                            }
                                        }
                                    ]
                                }
                            },
                        }
                    }
                ]
            }
        },
    }
    urls = []

    def fetch(url):
        urls.append(url)
        if url.endswith("/@LinusTechTips/videos"):
            return data
        return {}

    monkeypatch.setattr(youtube_lookup, "_fetch", fetch)
    assert youtube_lookup.latest() == ("aaaaaaaaaaa", "Public video")
    assert urls == [
        "https://www.youtube.com/channel/UCXuqSBlHAE6Xw-yeJA0Tunw/videos",
        "https://www.youtube.com/@LinusTechTips/videos",
    ]

    data["metadata"]["channelMetadataRenderer"]["externalId"] = "different-channel"
    assert youtube_lookup.latest() is None
