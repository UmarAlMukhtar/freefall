"""Resolve named Spotify playlists using the existing desktop and screen controls."""

import re
import time

import local_actions
import spotify


SPOTIFY = r"(?:spotify|spot if i)"
OPEN = rf"(?:open|launch|start) (?:the )?{SPOTIFY}(?: app)?[,.]?(?: and(?: then)?| then)? "
TITLE = r"[\w'’ -]{1,100}"
VISIBLE_REQUEST = re.compile(rf'In Spotify, play the exact playlist named "{TITLE}"', re.I)
ANNUAL = (
    r"(?:(?P<first>20\d{2}) (?:your )?(?:top )?songs|"
    r"your (?:top )?songs (?P<last>20\d{2}))"
)
PLAYLISTS = "org.mpris.MediaPlayer2.Playlists"
PLAYER = "org.mpris.MediaPlayer2.Player"
PROPERTIES = "org.freedesktop.DBus.Properties"
BUS_NAME = "org.mpris.MediaPlayer2.spotify"
OBJECT = "/org/mpris/MediaPlayer2"
MAX_PLAYLISTS = 500


def intent(text, preferred=""):
    command = local_actions.clean(text)
    opened = re.match(OPEN, command)
    if opened:
        command = command[opened.end() :]
    target = re.search(rf" (?:on|in|using) {SPOTIFY}$", command)
    if target:
        command = command[: target.start()]
    if not (target or opened) and preferred and preferred != "spotify":
        return None
    match = re.fullmatch(
        rf"(?:play|start playing) (?:the |my )?(?:(?P<title>{TITLE}) playlist|playlist (?:named |called )?(?P<named>{TITLE}))",
        command,
    )
    if not match:
        return None
    title = (match["title"] or match["named"]).strip()
    if not title or re.search(
        r"\b(?:and|then|on|in|using|spotify|youtube|you tube|apple music|amazon music|deezer|tidal)\b",
        title,
    ):
        return None
    yearly = re.fullmatch(ANNUAL, title)
    if yearly:
        return f"Your Top Songs {yearly['first'] or yearly['last']}"
    return title


class PlaylistUnavailable(Exception):
    """No usable playlist interface on the Spotify player."""


class PlaylistError(Exception):
    """The player responded, but the operation could not safely proceed."""


def _connect():
    from gi.repository import GLib

    gio = local_actions.gio()
    try:
        bus = gio.bus_get_sync(gio.BusType.SESSION, None)
    except GLib.Error:
        raise PlaylistUnavailable from None

    def call(interface, method, values=None, signature=None):
        try:
            return bus.call_sync(
                BUS_NAME,
                OBJECT,
                interface,
                method,
                GLib.Variant(signature, values) if signature else None,
                None,
                gio.DBusCallFlags.NO_AUTO_START,
                2000,
                None,
            ).unpack()
        except GLib.Error as exc:
            name = gio.DBusError.get_remote_error(exc)
            if (
                name == "org.freedesktop.DBus.Error.InvalidArgs"
                and interface == PROPERTIES
                and method == "Get"
                and values[0] == PLAYLISTS
            ):
                raise PlaylistUnavailable from None
            if name in {
                "org.freedesktop.DBus.Error.UnknownInterface",
                "org.freedesktop.DBus.Error.UnknownMethod",
                "org.freedesktop.DBus.Error.UnknownProperty",
                "org.freedesktop.DBus.Error.ServiceUnknown",
                "org.freedesktop.DBus.Error.NameHasNoOwner",
            }:
                raise PlaylistUnavailable from None
            raise PlaylistError from None

    return call


def _get(call, interface, name):
    return call(PROPERTIES, "Get", (interface, name), "(ss)")[0]


def _lookup(call, title):
    count = _get(call, PLAYLISTS, "PlaylistCount")
    ordering = _get(call, PLAYLISTS, "Orderings")
    if type(count) is not int or not 0 <= count <= MAX_PLAYLISTS or not ordering:
        raise PlaylistError
    rows = []
    for offset in range(0, count, 50):
        size = min(count - offset, 50)
        page = call(PLAYLISTS, "GetPlaylists", (offset, size, ordering[0], False), "(uusb)")[0]
        if len(page) != size:
            raise PlaylistError
        rows.extend(page)
    if _get(call, PLAYLISTS, "PlaylistCount") != count or len({row[0] for row in rows}) != count:
        raise PlaylistError
    matches = [row[0] for row in rows if row[1].casefold() == title.casefold()]
    return matches[0] if len(matches) == 1 else None


def _confirmed(call, identifier):
    active, playlist = _get(call, PLAYLISTS, "ActivePlaylist")
    return active is True and playlist[0] == identifier and _get(call, PLAYER, "PlaybackStatus") == "Playing"


def _play_local(title, report):
    try:
        call = _connect()
        identifier = _lookup(call, title)
    except (ImportError, PlaylistUnavailable):
        return False
    except (PlaylistError, IndexError, TypeError, ValueError):
        report("error", "Could not safely identify a Spotify playlist.")
        return True
    if not identifier:
        report("error", "Could not identify a unique playlist in Spotify.", "Check the exact name in your library.")
        return True
    try:
        confirmed = _confirmed(call, identifier)
    except PlaylistUnavailable:
        return False
    except (PlaylistError, IndexError, TypeError, ValueError):
        report("error", "Could not confirm the requested playlist is playing.")
        return True
    try:
        if not confirmed:
            call(PLAYLISTS, "ActivatePlaylist", (identifier,), "(o)")
            for attempt in range(6):
                if attempt:
                    time.sleep(0.5)
                if _confirmed(call, identifier):
                    break
            else:
                report("error", "Could not confirm the requested playlist is playing.")
                return True
        report("done", f"Playing {title} in Spotify.", "", player="spotify")
    except (PlaylistError, PlaylistUnavailable, IndexError, TypeError, ValueError):
        report("error", "Could not confirm the requested playlist is playing.")
    return True


def _playback():
    status = spotify._status()
    track = spotify._track()
    if not track or track == "/org/mpris/MediaPlayer2/TrackList/NoTrack":
        track = None
    return status, track


def _visible_pause(title, target):
    import point

    try:
        import pyatspi

        exact = point.normalize(title)
        labels = (f"pause {exact}", f"pause playlist {exact}", f"pause {exact} playlist")
        result = point.find_control(pyatspi, labels)
        return bool(result and f"pid:{result[2]}" == target)
    except Exception:
        # AT-SPI nodes may disappear or raise transport errors during traversal.
        return False


def _visible_result(title, target, before, report, recheck_target, request_error):
    private = f"pid:{target[0]}"
    partial = False
    for attempt in range(4):
        if attempt:
            time.sleep(0.5)
        try:
            recheck_target(target, "Spotify")
            after = _playback()
            playlist_active = after[0] == "Playing" and _visible_pause(title, private)
            recheck_target(target, "Spotify")
        except request_error:
            break
        if playlist_active:
            report("done", f"Playing {title} in Spotify.", "", player="spotify")
            return
        partial = after[0] == "Playing" and (
            before[0] in {"Paused", "Stopped"}
            or (before[1] is not None and after[1] is not None and before[1] != after[1])
        )
    else:
        if partial:
            report("done", "Spotify started playback. I couldn’t verify the playlist name.", "", player="spotify")
            return
    report("error", "Could not independently confirm the requested playlist is playing.", "Check Spotify.")


def _play_visible(title, report, hosted_request):
    # Hosted requests revalidate the focused app before sharing the window.
    # Import lazily because the hosted worker imports action's dispatcher.
    from hosted import RequestError, activate_target, recheck_semantic_target

    try:
        # The action worker already holds the input ticket for this handler.
        target = activate_target("Spotify", allow_launch=True, control=None, report=report)
        recheck_semantic_target(target, "Spotify")
    except RequestError:
        report("error", "Could not focus Spotify.", "Open the Spotify window and try again.")
        return

    before = _playback()
    report("status", "Finding the requested playlist in Spotify.", "Allow the window picker if prompted.")

    def callback(event, message, detail="", **metadata):
        if event == "done":
            _visible_result(title, target, before, report, recheck_semantic_target, RequestError)
        elif event == "error":
            report("error", message, detail)
        elif event == "status":
            report("status", message, detail)

    hosted_request(f'In Spotify, play the exact playlist named "{title}"', callback, spotify_target=target)


def perform(text, report, hosted_request, *, preferred="", local_only=False):
    title = intent(text, preferred)
    if title is None:
        return False
    report("status", "Finding the requested Spotify playlist.")
    if not _play_local(title, report):
        if local_only:
            report("error", "Spotify playlist controls are unavailable.")
        else:
            _play_visible(title, report, hosted_request)
    return True
