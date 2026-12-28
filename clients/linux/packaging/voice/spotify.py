"""Explicit Spotify commands against the desktop Spotify MPRIS player."""

import re
import subprocess
import time

import local_actions


MUSIC = r"(?:some |my |the )?(?:music|songs|audio)"
SPOTIFY = r"(?:spotify|spot if i)"
PLAY = rf"(?:(?:play|start playing)(?: {MUSIC}| something| a song)?|put on {MUSIC})"
LAUNCH = rf"(?:open|launch|start) (?:the )?{SPOTIFY}(?: app)?"
LAUNCH_AND = rf"{LAUNCH}[,.]?(?: (?:and|then|to)(?: then)?)?"
COMMANDS = {
    "play": (
        rf"{PLAY} (?:on|in|using) {SPOTIFY}",
        rf"put {MUSIC} on {SPOTIFY}",
        rf"{LAUNCH_AND} (?:{PLAY}|(?:resume|continue) playback)(?: (?:on|in|using) {SPOTIFY})?",
        rf"{LAUNCH_AND} put {MUSIC} on(?: {SPOTIFY})?",
        rf"(?:play|resume|continue) {SPOTIFY}(?: playback)?",
        rf"(?:resume|continue)(?: {MUSIC}| playback)? (?:on|in) {SPOTIFY}",
    ),
    "pause": (
        rf"pause {SPOTIFY}(?: playback)?",
        rf"pause(?: {MUSIC}| playback)? (?:on|in) {SPOTIFY}",
    ),
    "next": (rf"(?:skip|next|skip to (?:the )?next)(?: (?:track|song))? (?:on|in) {SPOTIFY}",),
    "previous": (rf"(?:previous|go back to (?:the )?previous)(?: (?:track|song))? (?:on|in) {SPOTIFY}",),
}


def _playerctl(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["/usr/bin/playerctl", "-p", "spotify", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _wait_until(read, accept, attempts):
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.5)
        value = read()
        if accept(value):
            return value
    return None


def _status():
    return _playerctl("status")


def _track():
    return _playerctl("metadata", "mpris:trackid")


def perform(text, report) -> bool:
    command = local_actions.clean(text)
    operation = next(
        (action for action, phrases in COMMANDS.items() if any(re.fullmatch(phrase, command) for phrase in phrases)),
        None,
    )
    if operation is None:
        return False

    status = _status()
    if status not in {"Playing", "Paused", "Stopped"}:
        if operation != "play":
            report("error", "Spotify playback is unavailable.", "Open Spotify and select some music first.")
            return True
        report("status", "Opening Spotify.")
        result = local_actions.launch_app("spotify")
        if not result.startswith(("Opened ", "Focused ")):
            report("error", result)
            return True
        status = _wait_until(_status, lambda value: value in {"Playing", "Paused", "Stopped"}, 12)
        if status is None:
            report(
                "error",
                "Focused Spotify, but playback is unavailable."
                if result.startswith("Focused ")
                else "Opened Spotify, but playback is unavailable.",
                "Sign in or select music in Spotify, then try again.",
            )
            return True

    if operation in {"play", "pause"}:
        expected = "Playing" if operation == "play" else "Paused"
        if status == expected or (
            _playerctl(operation) is not None and _wait_until(_status, lambda value: value == expected, 6) == expected
        ):
            report("done", f"Spotify is {expected.lower()}.")
        else:
            report(
                "error",
                f"Could not confirm Spotify {operation}.",
                "Check that Spotify is signed in and has music selected.",
            )
        return True

    previous_track = _track()
    if _playerctl(operation) is not None:
        changed_track = _wait_until(_track, lambda value: bool(value) and value != previous_track, 6)
        if previous_track and changed_track:
            report("done", "Changed the track in Spotify.")
            return True
    report("error", "Could not confirm a different track in Spotify.", "Check that Spotify has music queued.")
    return True
