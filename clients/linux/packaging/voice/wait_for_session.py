"""Wait for the graphical socket before launching GTK at login."""

import os
from pathlib import Path
import stat
import sys
import time


def graphical_socket() -> Path | None:
    wayland = os.environ.get("WAYLAND_DISPLAY")
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if wayland and (os.path.isabs(wayland) or runtime):
        return Path(wayland) if os.path.isabs(wayland) else Path(runtime) / wayland
    if os.environ.get("XDG_SESSION_TYPE") == "wayland":
        return None
    display = os.environ.get("DISPLAY", "")
    if display.startswith(":"):
        number = display[1:].split(".", 1)[0]
        if number.isdigit():
            return Path("/tmp/.X11-unix") / f"X{number}"
    return None


def main() -> int:
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        socket = graphical_socket()
        if socket is not None:
            try:
                if stat.S_ISSOCK(socket.stat().st_mode):
                    return 0
            except OSError:
                pass
        time.sleep(0.5)
    return 1


if __name__ == "__main__":
    sys.exit(main())
