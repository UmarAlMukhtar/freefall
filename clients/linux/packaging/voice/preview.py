"""Bounded, latest-only speech recognition jobs for the microphone listener."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
from typing import Callable


@dataclass
class Job:
    pcm: bytes
    ask: Callable[[bytes], str]
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: threading.Event = field(default_factory=threading.Event)
    text: str = ""
    failed: bool = False
    verify: Callable[[bytes], str] | None = None
    verify_length: int | None = None
    speaker: str = "unavailable"

    def result(self) -> str:
        if not self.done.wait(42) or self.failed or self.cancelled.is_set():
            raise RuntimeError("Local English transcription is unavailable. Try again.")
        return self.text


class PreviewWorker:
    """One inference thread owns the recognizer and at most one pending job."""

    def __init__(self, transcriber):
        self.transcriber = transcriber
        self.condition = threading.Condition()
        self.pending: Job | None = None
        self.running: Job | None = None
        self.stopped = False
        self.thread = threading.Thread(target=self.run, daemon=True, name="voice-recognizer")
        self.thread.start()

    def submit(self, pcm, ask, *, verify=None, verify_length=None) -> Job:
        job = Job(pcm, ask, verify=verify, verify_length=verify_length)
        with self.condition:
            if self.stopped:
                raise RuntimeError("Local speech is stopped.")
            self.discard_pending()
            self.pending = job
            self.condition.notify()
        return job

    def discard(self):
        with self.condition:
            self.discard_pending()
            if self.running is not None:
                # Native inference completes in the warm subprocess. A
                # cancelled result skips speaker verification and publication.
                self.running.cancelled.set()

    def discard_pending(self):
        job, self.pending = self.pending, None
        if job is not None:
            job.cancelled.set()
            job.failed = True
            job.pcm = b""
            job.done.set()

    def run(self):
        # Startup and all inference share the same owner. A failed prewarm can
        # be retried on the next job.
        try:
            try:
                self.transcriber.start()
            except (OSError, RuntimeError):
                pass
            while True:
                with self.condition:
                    while not self.stopped and self.pending is None:
                        self.condition.wait()
                    if self.stopped:
                        return
                    job, self.pending = self.pending, None
                    self.running = job
                try:
                    job.text = job.ask(job.pcm)
                    if job.verify is not None and job.text and not job.cancelled.is_set():
                        job.speaker = job.verify(job.pcm[: job.verify_length])
                except (OSError, RuntimeError, ValueError):
                    job.failed = True
                finally:
                    with self.condition:
                        if job.cancelled.is_set():
                            job.text = ""
                            job.speaker = "unavailable"
                            job.failed = True
                        job.pcm = b""
                        job.done.set()
                        self.running = None
                del job
        finally:
            self.transcriber.close()

    def close(self):
        with self.condition:
            self.stopped = True
            self.discard()
            self.condition.notify_all()
        self.thread.join(timeout=0.2)
        # A live process is also bound to the listener by parent-death signal.
        # Break a running inference if the listener needs to terminate.
        if self.thread.is_alive():
            proc = self.transcriber.proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            self.thread.join(timeout=1)
