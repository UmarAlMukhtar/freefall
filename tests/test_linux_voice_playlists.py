"""Named Spotify playback routes only the verified playlist or scoped app."""

from pathlib import Path
import sys

import pytest

VOICE_DIR = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE_DIR))
try:
    import playlists
finally:
    sys.path.remove(str(VOICE_DIR))


@pytest.mark.parametrize(
    ("command", "title"),
    [
        ("Play the 2026 Your Songs playlist", "Your Top Songs 2026"),
        ("Play my Discover Weekly playlist on Spotify", "discover weekly"),
        ("Open Spotify and play the Your Songs 2025 playlist", "Your Top Songs 2025"),
        ("Play the playlist called Your Top Songs 2026", "Your Top Songs 2026"),
        ("Play the Focus playlist using Spot if I", "focus"),
    ],
)
def test_intent(command, title):
    assert playlists.intent(command) == title


@pytest.mark.parametrize(
    "command",
    [
        "Play my Discover Weekly playlist on YouTube",
        "Play my Discover Weekly playlist on Apple Music",
        "Play my Discover Weekly playlist and close Spotify",
        "Play my Discover Weekly and open browser playlist",
        "Play music on Spotify",
        "Play a song on Spotify",
        "Play the playlist named Focus using YouTube",
    ],
)
def test_other_requests_not_intercepted(command):
    assert playlists.intent(command) is None


def test_other_preferred_player():
    assert playlists.intent("play the daily mix playlist", "brave") is None
    assert playlists.intent("play the daily mix playlist on Spotify", "brave") == "daily mix"


@pytest.fixture
def player(monkeypatch):
    rows = [("/playlist/0", "Discover Weekly", "")]
    reports = []
    activated = []
    active = [False, ("/none", "", "")]
    status = ["Playing"]

    def call(interface, method, values=None, signature=None):
        if method == "Get":
            return (
                {
                    "PlaylistCount": len(rows),
                    "Orderings": ["Alphabetical"],
                    "ActivePlaylist": tuple(active),
                    "PlaybackStatus": status[0],
                }[values[1]],
            )
        if method == "GetPlaylists":
            offset, size, _, _ = values
            return (rows[offset : offset + size],)
        assert method == "ActivatePlaylist"
        activated.append(values[0])
        active[:] = True, next(row for row in rows if row[0] == values[0])
        return ()

    def report(event, message, detail="", **metadata):
        reports.append((event, message, detail, metadata))

    def forbidden(*args):
        pytest.fail("Unexpected hosted request")

    monkeypatch.setattr(playlists, "_connect", lambda: call)
    monkeypatch.setattr(playlists.time, "sleep", lambda value: None)
    return rows, activated, status, reports, lambda text: playlists.perform(text, report, forbidden)


def test_exact_playlist_and_verified_playback(player):
    rows, activated, _, reports, perform = player
    rows.append(("/playlist/1", "Discover Weekly archive", ""))
    assert perform("play the Discover Weekly playlist")
    assert activated == ["/playlist/0"]
    assert reports[-1][0] == "done"
    assert reports[-1][3] == {"player": "spotify"}


def test_ambiguous_title_refused(player):
    rows, activated, _, reports, perform = player
    rows.append(("/playlist/1", "DISCOVER WEEKLY", ""))
    assert perform("play the Discover Weekly playlist")
    assert not activated
    assert reports[-1][0] == "error"


def test_no_inexact_resolution(player):
    _, activated, _, reports, perform = player
    assert perform("play the Discover playlist")
    assert not activated
    assert reports[-1][0] == "error"


def test_active_playlist_without_playing_is_not_success(player):
    _, activated, status, reports, perform = player
    status[0] = "Paused"
    assert perform("play the Discover Weekly playlist")
    assert activated == ["/playlist/0"]
    assert reports[-1][0] == "error"


@pytest.mark.parametrize(
    ("focused", "changes_focus", "before", "after", "pause_pid", "expected"),
    [
        (False, False, ("Paused", "/old"), ("Playing", "/new"), 123, "error"),
        (True, True, ("Paused", "/old"), ("Playing", "/new"), 123, "error"),
        (True, False, ("Playing", "/old"), ("Playing", "/old"), None, "error"),
        (True, False, ("Playing", "/old"), ("Playing", "/old"), 789, "error"),
        (True, False, ("Paused", "/old"), ("Paused", "/new"), 123, "error"),
        (True, False, ("Paused", "/old"), ("Playing", "/new"), 123, "verified"),
        (True, False, ("Playing", "/old"), ("Playing", "/old"), 123, "verified"),
        (True, False, ("Paused", "/old"), ("Playing", "/old"), None, "partial"),
        (True, False, ("Playing", "/old"), ("Playing", "/new"), None, "partial"),
    ],
)
def test_fallback_requires_independent_evidence(
    monkeypatch, focused, changes_focus, before, after, pause_pid, expected
):
    import types

    reports = []
    hosted = []

    class RequestError(Exception):
        pass

    target = (123, "0xabc")

    def activate_target(name, *, allow_launch, control, report):
        assert name == "Spotify"
        assert allow_launch is True and control is None and callable(report)
        if not focused:
            raise RequestError
        return target

    def recheck_semantic_target(expected_target, name):
        assert name == "Spotify"
        # A different window can belong to the same Spotify process.
        actual = (123, "0xdef") if changes_focus and hosted else target
        if expected_target != actual:
            raise RequestError

    monkeypatch.setitem(
        sys.modules,
        "hosted",
        types.SimpleNamespace(
            RequestError=RequestError,
            activate_target=activate_target,
            recheck_semantic_target=recheck_semantic_target,
        ),
    )

    def unavailable():
        raise playlists.PlaylistUnavailable

    monkeypatch.setattr(playlists, "_connect", unavailable)
    monkeypatch.setattr(playlists, "_playback", lambda: after if hosted else before)
    monkeypatch.setattr(playlists.time, "sleep", lambda seconds: None)
    monkeypatch.setitem(sys.modules, "pyatspi", types.SimpleNamespace())

    def find_control(api, labels):
        assert labels == (
            "pause your top songs 2026",
            "pause playlist your top songs 2026",
            "pause your top songs 2026 playlist",
        )
        return (object(), object(), pause_pid) if pause_pid is not None else None

    monkeypatch.setitem(
        sys.modules, "point", types.SimpleNamespace(find_control=find_control, normalize=lambda text: text.lower())
    )

    def hosted_request(command, callback, *, spotify_target):
        assert spotify_target == target
        hosted.append(command)
        callback("done", "Started playback.", "", screen_context=True)

    assert playlists.perform(
        "play the 2026 Your Songs playlist",
        lambda *args, **metadata: reports.append((args, metadata)),
        hosted_request,
    )
    assert hosted == (['In Spotify, play the exact playlist named "Your Top Songs 2026"'] if focused else [])
    terminal, metadata = reports[-1]
    if expected == "error":
        assert terminal[0] == "error"
    else:
        assert terminal[0] == "done"
        assert metadata == {"player": "spotify"}
        if expected == "verified":
            assert terminal[1] == "Playing Your Top Songs 2026 in Spotify."
        else:
            assert "couldn’t verify the playlist name" in terminal[1]


def test_local_only_never_uses_hosted(monkeypatch):
    reports = []

    def unavailable():
        raise playlists.PlaylistUnavailable

    def forbidden(*args):
        pytest.fail("Unexpected screen request")

    monkeypatch.setattr(playlists, "_connect", unavailable)
    monkeypatch.setattr(playlists, "_play_visible", forbidden)
    assert playlists.perform(
        "play the Discover Weekly playlist", lambda *args: reports.append(args), forbidden, local_only=True
    )
    assert reports[-1][0] == "error"


def test_invalid_args_from_playlist_property_is_unavailable(monkeypatch):
    import types

    class DBusError(Exception):
        pass

    def fail(*args):
        raise DBusError

    glib = types.SimpleNamespace(Error=DBusError, Variant=lambda *args: args)
    gio = types.SimpleNamespace(
        bus_get_sync=lambda *args: types.SimpleNamespace(call_sync=fail),
        BusType=types.SimpleNamespace(SESSION=1),
        DBusCallFlags=types.SimpleNamespace(NO_AUTO_START=1),
        DBusError=types.SimpleNamespace(get_remote_error=lambda exc: "org.freedesktop.DBus.Error.InvalidArgs"),
    )
    monkeypatch.setitem(sys.modules, "gi.repository", types.SimpleNamespace(GLib=glib))
    monkeypatch.setattr(playlists.local_actions, "gio", lambda: gio)
    call = playlists._connect()
    with pytest.raises(playlists.PlaylistUnavailable):
        playlists._get(call, playlists.PLAYLISTS, "PlaylistCount")
    with pytest.raises(playlists.PlaylistError):
        playlists._get(call, playlists.PLAYER, "PlaybackStatus")
    with pytest.raises(playlists.PlaylistError):
        call(playlists.PLAYLISTS, "ActivatePlaylist", ("/playlist/0",), "(o)")


def test_unavailable_playlist_property_after_activation_does_not_fallback(monkeypatch, player):
    _, activated, _, reports, perform = player
    original = playlists._connect()

    def call(interface, method, values=None, signature=None):
        if activated and method == "Get" and values[1] == "ActivePlaylist":
            raise playlists.PlaylistUnavailable
        return original(interface, method, values, signature)

    monkeypatch.setattr(playlists, "_connect", lambda: call)
    assert perform("play the Discover Weekly playlist")
    assert activated == ["/playlist/0"]
    assert reports[-1][0] == "error"
