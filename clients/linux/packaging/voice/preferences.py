"""Private preferences for the Linux voice assistant."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unicodedata

MIN_FOLLOWUP_SECONDS = 5
MAX_FOLLOWUP_SECONDS = 15
MAX_INSTRUCTIONS = 360
MAX_FILE_BYTES = 8192
FILENAME = "preferences.json"

ANSWER_TOKENS = {"quick": 160, "balanced": 256, "careful": 350}
POINTER_DURATION = {"slow": 0.28, "normal": 0.16, "fast": 0.08}
DEFAULTS = {
    "response_speed": "balanced",
    "pointer_speed": "normal",
    "instructions": "",
    "followup_seconds": MAX_FOLLOWUP_SECONDS,
    "continuous_followup": False,
    "reviewed_gestures": False,
    "action_countdown": False,
}


def config_dir() -> Path:
    xdg = Path(os.environ.get("XDG_CONFIG_HOME", ""))
    return (xdg if xdg.is_absolute() else Path.home() / ".config") / "freefall"


def _normalize(values: dict, *, strict: bool) -> dict:
    def valid(key, value):
        if key == "response_speed":
            return isinstance(value, str) and value in ANSWER_TOKENS
        if key == "pointer_speed":
            return isinstance(value, str) and value in POINTER_DURATION
        if key == "followup_seconds":
            return type(value) is int and MIN_FOLLOWUP_SECONDS <= value <= MAX_FOLLOWUP_SECONDS
        if key in {"continuous_followup", "reviewed_gestures", "action_countdown"}:
            return type(value) is bool
        return (
            isinstance(value, str)
            and len(value) <= MAX_INSTRUCTIONS
            and all(unicodedata.category(char) not in {"Cc", "Cs", "Zl", "Zp"} for char in value)
        )

    result = DEFAULTS.copy()
    for key in DEFAULTS:
        if key in values:
            value = values[key]
            if valid(key, value):
                result[key] = value.strip() if key == "instructions" else value
            elif strict:
                raise ValueError(f"Invalid preference {key}")
    return result


def _open_dir(directory: Path) -> int:
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    metadata = os.fstat(fd)
    # An existing Freefall directory can be readable by other users. The new
    # file is always private, and the directory must not be writable by others.
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o022:
        os.close(fd)
        raise PermissionError("The Freefall preferences directory is not trusted")
    return fd


def load() -> dict:
    """Read current preferences with defaults for missing or invalid values."""
    try:
        directory_fd = _open_dir(config_dir())
        try:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(FILENAME, flags, dir_fd=directory_fd)
            with os.fdopen(fd, "rb") as source:
                metadata = os.fstat(source.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
                    return DEFAULTS.copy()
                data = source.read(MAX_FILE_BYTES + 1)
            if len(data) <= MAX_FILE_BYTES:
                values = json.loads(data)
                if isinstance(values, dict) and type(values.get("version")) is int and values["version"] == 1:
                    return _normalize(values, strict=False)
        finally:
            os.close(directory_fd)
    except (OSError, ValueError, RecursionError):
        pass
    return DEFAULTS.copy()


def save(values: dict) -> dict:
    """Validate and atomically save the complete form. Raise if saving fails."""
    normalized = _normalize(values, strict=True)
    data = json.dumps({"version": 1, **normalized}, ensure_ascii=False, indent=2) + "\n"
    directory = config_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory_fd = _open_dir(directory)
    temporary = None
    try:
        # Use the open directory even if its initial pathname changes.
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=f"/proc/self/fd/{directory_fd}",
            prefix=".preferences-",
            delete=False,
        ) as destination:
            temporary = Path(destination.name).name
            destination.write(data)
            destination.flush()
            os.fsync(destination.fileno())
        os.replace(temporary, FILENAME, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        temporary = None
        os.fsync(directory_fd)
    finally:
        try:
            if temporary is not None:
                try:
                    os.unlink(temporary, dir_fd=directory_fd)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory_fd)
    return normalized


def answer_policy() -> tuple[int, str]:
    """Return answer-generation preferences for the local text path only."""
    settings = load()
    return ANSWER_TOKENS[settings["response_speed"]], settings["instructions"]


def main(argv: list[str]) -> int:
    if argv != ["--window"]:
        print("Usage: preferences.py --window", file=sys.stderr)
        return 2
    # The installed launcher uses Python's isolated mode.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from memory_panel import show_preferences

        show_preferences()
    except (ImportError, RuntimeError, ValueError):
        print("Freefall settings require GTK 3 and an active graphical session.", file=sys.stderr)
        return 1
    finally:
        sys.path.pop(0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
