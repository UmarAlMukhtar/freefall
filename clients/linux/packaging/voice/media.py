"""Contextual controls for existing desktop MPRIS sessions."""

import json
import re
import subprocess
import time


MEDIA = r"(?:the |this |that |current )?(?:music|audio|media|playback|song|track|video)"
REFERENCE = rf"(?:it|that|this|{MEDIA})"
COMMANDS = {
    "pause": (rf"pause(?: {REFERENCE})?",),
    "play": (
        rf"(?:resume|continue)(?: playing)?(?: {REFERENCE})?",
        rf"(?:play|start playing) {REFERENCE}(?: again)?",
        r"play",
    ),
    "next": (
        rf"skip(?: {REFERENCE})?",
        r"(?:skip to |go to |play )?(?:the )?next(?: song| track| video)?",
    ),
    "previous": (r"(?:go back to |go to |play )?(?:the )?(?:previous|last)(?: song| track| video)?",),
}
PLAYER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
VIDEO_PLAYERS = {"brave", "firefox", "chromium", "chrome", "vlc", "mpv"}
NO_TRACK = "/org/mpris/MediaPlayer2/TrackList/NoTrack"
CLASSES = {
    "spotify": {"spotify", "com.spotify.client"},
    "brave": {"brave", "brave-browser", "brave-browser-stable", "com.brave.browser"},
    "firefox": {"firefox", "firefox-esr", "org.mozilla.firefox"},
    "chromium": {"chromium", "chromium-browser", "org.chromium.chromium"},
    "chrome": {"chrome", "google-chrome", "google-chrome-stable", "com.google.chrome"},
    "vlc": {"vlc", "org.videolan.vlc"},
    "mpv": {"mpv", "io.mpv.mpv"},
}


def _run(*argv):
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _playerctl(player, *args):
    return _run("/usr/bin/playerctl", "-p", player, *args)


def _names():
    output = _run("/usr/bin/playerctl", "-l")
    names = dict.fromkeys((output or "").splitlines())
    return [
        name
        for name in names
        if PLAYER_NAME.fullmatch(name)
        and name.casefold().removeprefix("org.mpris.mediaplayer2.").split(".")[0]
        not in {"playerctld", "playerctl", "mpris-proxy", "proxy", "mpris_proxy"}
    ]


def _selectable(name, names):
    # playerctl accepts base names as selectors for instance-qualified names.
    # A base selector shared by two advertised sessions is not safe to use.
    return not any(other.startswith(name + ".") for other in names if other != name)


def _focus(candidates):
    raw = _run("/usr/bin/hyprctl", "activewindow", "-j")
    try:
        window = json.loads(raw or "{}")
        classes = {str(window.get(key, "")).casefold() for key in ("class", "initialClass")}
        pid = window.get("pid")
    except (ValueError, AttributeError):
        return None
    matching = [name for name in candidates if CLASSES.get(name.split(".")[0].casefold(), {name.casefold()}) & classes]
    pid_matches = [name for name in matching if isinstance(pid, int) and name.endswith(f".instance{pid}")]
    if len(pid_matches) == 1:
        return pid_matches[0]
    return matching[0] if len(matching) == 1 else None


def _choose(operation, players):
    # Status identifies the likely target for pause. For resume, mixed active
    # and paused players remain ambiguous without explicit context or focus.
    if operation == "pause":
        playing = [name for name, value in players.items() if value == "Playing"]
        if playing:
            return playing[0] if len(playing) == 1 else _focus(playing)
    if len(players) == 1:
        return next(iter(players))
    return _focus(players) if players else None


def _track_id(value):
    track = (value or "").strip().strip("\"'").strip()
    return track if track and track != NO_TRACK else None


def _confirm(player, argument, expected):
    for attempt in range(3):
        if attempt:
            time.sleep(0.2)
        if expected(_playerctl(player, *argument)):
            return True
    return False


def perform(text, report, preferred="") -> bool:
    command = " ".join(text.casefold().split()).strip(" .,!?:;")
    operation = next(
        (
            action
            for action, patterns in COMMANDS.items()
            if any(re.fullmatch(pattern, command) for pattern in patterns)
        ),
        None,
    )
    if operation is None:
        return False

    contextual_only = command in {"play", "continue", "next", "previous", "last"}
    if contextual_only and not preferred:
        return False

    video = bool(re.search(r"\bvideo\b", command))
    # A video request may target the focused browser after an audio-only
    # session. Other playback follow-ups stay with the remembered instance.
    bound = preferred if not video or preferred.split(".")[0].casefold() in VIDEO_PLAYERS else ""

    def failed(message, detail=""):
        if bound:
            report("error", message, detail, retain_media_context=True)
        else:
            report("error", message, detail)

    names = _names()
    if len(names) > 8:
        failed("Too many desktop media players to safely identify one.")
        return True
    players = {
        name: value
        for name in names
        if (not bound or name == bound)
        and _selectable(name, names)
        and (value := _playerctl(name, "status")) in {"Playing", "Paused"}
    }
    if bound:
        if bound not in players:
            failed("The previous media player is no longer available.", "Open the player or name another app.")
            return True
        player = bound
    elif any(not _selectable(name, names) for name in names):
        # A colliding base selector makes it unsafe to infer a singleton.
        report("error", "Could not distinguish the desktop media players.")
        return True
    elif video:
        video_players = [name for name in players if name.split(".")[0].casefold() in VIDEO_PLAYERS]
        player = _focus(video_players) if video_players else None
        if player is None:
            return False
    else:
        player = _choose(operation, players)
    if player is None:
        report("error", "Could not identify the intended media player.", "Focus the player or name the app.")
        return True

    if operation in {"play", "pause"}:
        desired = "Playing" if operation == "play" else "Paused"
        if players[player] == desired:
            report("done", f"Playback is {desired.lower()}.", "", player=player)
            return True
        old_track = None
    else:
        old_track = _track_id(_playerctl(player, "metadata", "mpris:trackid"))
        if not old_track:
            failed("Could not identify the current track.")
            return True

    # Refresh discovery before the mutation in case a session disappeared or
    # a new instance registered under the same selector in the meantime.
    current = _names()
    if player not in current or not _selectable(player, current):
        failed("The selected media player is no longer available.")
        return True
    if _playerctl(player, operation) is not None:
        if old_track is None:
            confirmed = _confirm(player, ("status",), lambda value: value == desired)
            message = f"Playback is {desired.lower()}."
        else:
            confirmed = _confirm(
                player,
                ("metadata", "mpris:trackid"),
                lambda value: _track_id(value) not in {None, old_track},
            )
            message = "Changed the track."
        if confirmed:
            report("done", message, "", player=player)
            return True
    failed("Could not confirm the requested playback change.")
    return True
