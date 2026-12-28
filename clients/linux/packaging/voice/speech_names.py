"""Opt-in local memory for explicitly corrected desktop application names."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_actions

_FILENAME = "voice-app-corrections.json"
_LIMIT = 64
_MAX_BYTES = 8192
_TARGETS = {
    "brave": "brave",
    "brave browser": "brave",
    "firefox": "firefox",
    "calculator": "calculator",
    "files": "files",
    "file manager": "files",
    "text editor": "text editor",
    "editor": "text editor",
    "vs code": "vs code",
    "visual studio code": "vs code",
    "v s code": "vs code",
    "spotify": "spotify",
    "browser": "browser",
    "web browser": "browser",
}
_SAFE = frozenset(_TARGETS.values())
_EXISTING = set(local_actions.APP_ALIASES) | set(local_actions.SITES) | {"browser", "web browser"}
_BLOCKED = {word for name in _EXISTING - _TARGETS.keys() for word in name.split()} | set(
    (
        "open launch start close quit stop cancel yes no confirm okay ok correct remember forget "
        "please can could would should do run execute command shell sudo root bash zsh fish "
        "install uninstall update remove delete erase shutdown restart reboot power off "
        "search google find play pause resume skip next previous volume mute brightness "
        "send message mail email call text type paste copy cut click scroll press key "
        "enter password passcode secret token pin code credentials login logout sign "
        "account settings terminal kitty console browser www http https com org net "
        "then and or with without on from to for my your the a an it this that "
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen "
        "fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy "
        "eighty ninety zero hundred thousand million"
    ).split()
)
# These are known speech spellings, not fuzzy matches.
_SPEECH_TARGETS = {name.replace(" ", ""): target for name, target in _TARGETS.items()}
_SPEECH_TARGETS.update({"spotifi": "spotify", "spotafy": "spotify"})


def _name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z ]{1,48}", value):
        return ""
    normalized = " ".join(value.lower().split())
    return normalized if 1 <= len(normalized.split()) <= 4 else ""


def target_for(name: str) -> str:
    """Resolve only known application aliases and bounded speech spellings."""
    value = _name(name)
    return _SPEECH_TARGETS.get(value.replace(" ", ""), "")


_CORRECTION_KEY = re.compile(r"[0-9a-f]{64}")


def valid_key(key: str) -> bool:
    return isinstance(key, str) and _CORRECTION_KEY.fullmatch(key) is not None


def key_for(name: str) -> str:
    """Return the private lookup key for an eligible unrecognized name."""
    value = _name(name)
    if not value or value in _EXISTING:
        return ""
    if not target_for(value) and (set(value.split()) & _BLOCKED):
        return ""
    if value.replace(" ", "") in {name.replace(" ", "") for name in _EXISTING - _TARGETS.keys()}:
        return ""
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@contextmanager
def _directory(create: bool = False):
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not base.is_absolute():
        base = Path.home() / ".local/state"
    if create:
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    base_fd = os.open(base, flags)
    try:
        info = os.fstat(base_fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError("Unsafe state directory")
        if create:
            try:
                os.mkdir("freefall", mode=0o700, dir_fd=base_fd)
            except FileExistsError:
                pass
        directory = os.open("freefall", flags, dir_fd=base_fd)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError("Unsafe voice state directory")
            fcntl.flock(directory, fcntl.LOCK_EX)
            yield directory
        finally:
            os.close(directory)
    finally:
        os.close(base_fd)


def _read(directory: int) -> dict[str, str]:
    try:
        fd = os.open(_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise PermissionError("Unsafe voice state file")
        payload = file.read(_MAX_BYTES + 1)
    if len(payload) > _MAX_BYTES:
        return {}
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError):
        return {}
    if not isinstance(data, dict) or len(data) > _LIMIT:
        return {}
    if not all(valid_key(key) and isinstance(target, str) and target in _SAFE for key, target in data.items()):
        return {}
    return data


def recall(key: str) -> str:
    if not valid_key(key):
        return ""
    try:
        with _directory() as directory:
            return _read(directory).get(key, "")
    except OSError:
        return ""


def remember(key: str, target: str) -> bool:
    if not valid_key(key) or not isinstance(target, str) or target not in _SAFE:
        return False
    try:
        with _directory(create=True) as directory:
            data = _read(directory)
            data.pop(key, None)
            data[key] = target
            data = dict(list(data.items())[-_LIMIT:])
            temporary = f".{_FILENAME}.{secrets.token_hex(8)}"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as file:
                    os.fchmod(file.fileno(), 0o600)
                    json.dump(data, file, separators=(",", ":"))
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, _FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def forget() -> bool:
    try:
        with _directory() as directory:
            os.unlink(_FILENAME, dir_fd=directory)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if sys.argv[1:] == ["--forget"] and forget() else 1)
