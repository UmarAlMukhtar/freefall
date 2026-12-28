"""Send a bounded literal burst after a caller revalidates desktop input.

A successful result means the compositor received the text request. The caller still
has to independently verify the exact insertion in the intended field.
"""

import os
from pathlib import Path
import re
import select
import stat
import subprocess
import time


# 512 Unicode characters occupy at most 2048 UTF-8 bytes in one IME commit.
MAX_TEXT = 512
TRANSPORT = Path(__file__).resolve().with_name("freefall-text")
DISPLAY_NAME = re.compile(r"wayland-[A-Za-z0-9_-]{1,64}")
READY = b"freefall-text-ready-v1\n"


class Unavailable(RuntimeError):
    """The helper did not attempt to send input."""


def _trusted_helper():
    try:
        entry = TRANSPORT.lstat()
        return (
            stat.S_ISREG(entry.st_mode)
            and entry.st_uid in (0, os.getuid())
            and not entry.st_mode & 0o7022
            and os.access(TRANSPORT, os.X_OK)
        )
    except OSError:
        return False


def _read_ready(fd):
    deadline = time.monotonic() + 1.2
    received = bytearray()
    while len(received) < len(READY):
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            return False
        chunk = os.read(fd, len(READY) - len(received) + 1)
        if not chunk:
            return False
        received.extend(chunk)
        if not READY.startswith(received):
            return False
    return received == READY


def send(literal, ready):
    """Send printable text only if ready() permits this specific request.

    Unavailable means no text insertion was attempted. A False result after sending
    permission means dispatch is uncertain and must never be retried.
    """
    if (
        not isinstance(literal, str)
        or not 0 < len(literal) <= MAX_TEXT
        or not literal.isprintable()
        or not callable(ready)
    ):
        raise Unavailable("Unsupported literal input.")
    if (
        not os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        or not DISPLAY_NAME.fullmatch(os.environ.get("WAYLAND_DISPLAY", ""))
        or not _trusted_helper()
    ):
        raise Unavailable("No supported input transport.")
    data = literal.encode("utf-8")
    environment = os.environ.copy()
    environment.pop("WAYLAND_SOCKET", None)
    try:
        process = subprocess.Popen(
            [str(TRANSPORT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=environment,
            bufsize=0,
        )
    except OSError:
        raise Unavailable("Could not start literal input.") from None

    committed = False
    try:
        request = len(data).to_bytes(2, "big") + data
        if os.write(process.stdin.fileno(), request) != len(request):
            raise Unavailable("The input helper did not receive the text.")
        if not _read_ready(process.stdout.fileno()):
            raise Unavailable("The input helper did not become ready.")
        if not ready():
            raise Unavailable("The focused field changed before input.")
        # Do not retry anything after sending permission, even on a lost reply.
        committed = True
        if os.write(process.stdin.fileno(), b"go\n") != 3:
            return False
        return process.wait(timeout=1.4) == 0
    except (OSError, subprocess.TimeoutExpired):
        if not committed:
            raise Unavailable("The input helper stopped before sending text.") from None
        return False
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdin.close()
        process.stdout.close()
