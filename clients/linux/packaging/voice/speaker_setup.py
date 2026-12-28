#!/usr/bin/env python3
"""Guided local enrollment. Audio samples live only in this child process."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))

from accent import RECORDER, RECORDER_LAUNCH, bind_to_parent, report
from speaker import RATE, VoiceProfile, usable_audio


READINGS = (
    "Hey Freefall, could you tell me the time this afternoon?",
    "Please bring the fresh vegetables and a glass of water.",
    "The bright red train will arrive shortly before the evening.",
)
SAMPLE_SECONDS = 6
READING_PAUSE = 2
TIME_LIMIT = 100


class EnrollmentError(RuntimeError):
    pass


def recording(line: str, index: int) -> bytes:
    report("status", f"Prepare reading {index} of {len(READINGS)}", line)
    time.sleep(READING_PAUSE)
    proc = subprocess.Popen(
        ["/usr/bin/python3", "-I", "-c", RECORDER_LAUNCH, str(os.getpid()), *RECORDER],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            if not selector.select(3) or not os.read(proc.stdout.fileno(), 8192):
                raise EnrollmentError("The microphone did not become ready.")
            report("status", f"Read aloud ({index}/{len(READINGS)}): {line}", "Speak now. You have six seconds.")
            pcm = bytearray()
            deadline = time.monotonic() + SAMPLE_SECONDS
            limit = RATE * SAMPLE_SECONDS * 2
            while len(pcm) < limit:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    break
                chunk = os.read(proc.stdout.fileno(), min(8192, limit - len(pcm)))
                if not chunk:
                    raise EnrollmentError("The microphone stopped responding.")
                pcm.extend(chunk)
            return bytes(pcm[: len(pcm) & ~1])
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        proc.stdout.close()


def enroll(profile, *, record=recording, notify=report, quality=usable_audio, pause=time.sleep):
    if profile.enabled():
        raise EnrollmentError("A voice enrollment already exists. Forget it before enrolling again.")
    notify(
        "status",
        "Enroll your voice",
        "Your voiceprint stays on this computer. No audio is saved. "
        "Choose a quiet room and speak alone. Stop cancels enrollment.",
    )
    pause(3)
    samples = []
    retried = False
    try:
        for index, line in enumerate(READINGS, 1):
            pcm = record(line, index)
            if quality(pcm, enrollment=True) is None:
                if retried:
                    raise EnrollmentError("The voice sample was too weak or noisy. Try again in a quiet room.")
                retried = True
                del pcm
                notify("status", "Let's try that reading again.", "Speak clearly and close to your microphone.")
                pause(1)
                pcm = record(line, index)
                if quality(pcm, enrollment=True) is None:
                    raise EnrollmentError("The voice sample was too weak or noisy. Try again in a quiet room.")
            samples.append(pcm)
            del pcm
        notify("status", "Checking your voice locally", "You can stop speaking now.")
        try:
            profile.enroll(samples)
        except ValueError:
            raise EnrollmentError(
                "Voice enrollment could not finish. Read the lines alone in a quiet room and try again."
            ) from None
    finally:
        samples.clear()
    notify("done", "Voice enrollment complete.", "Your local voiceprint is ready to use.")


def cancelled(_signum, _frame):
    raise SystemExit(1)


def timed_out(_signum, _frame):
    report("error", "Voice enrollment timed out. Please try again.")
    os._exit(1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    args = parser.parse_args()
    try:
        bind_to_parent()
        signal.signal(signal.SIGTERM, cancelled)
        signal.signal(signal.SIGINT, cancelled)
        signal.signal(signal.SIGALRM, timed_out)
        signal.alarm(TIME_LIMIT)
        enroll(VoiceProfile(args.model_dir))
        return 0
    except EnrollmentError as exc:
        report("error", str(exc))
    except (OSError, RuntimeError, ValueError, ImportError):
        report("error", "Voice enrollment could not finish. Check your microphone and try again.")
    finally:
        signal.alarm(0)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
