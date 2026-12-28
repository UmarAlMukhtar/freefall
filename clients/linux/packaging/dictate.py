#!/usr/bin/env python3
"""Record one short dictation and transcribe it with the installed local model.

Send a newline on stdin to finish. Closing stdin without a newline cancels.
At the recording limit, transcribe the audio collected so far.
"""

import argparse
import asyncio
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import time
import unicodedata
from array import array

from freefall.audio.local_speech import LocalSpeechError, LocalTranscription
from freefall.audio.sources import read_wav

RATE = 16_000
LIMIT = 30
MAX_BYTES = RATE * LIMIT * 2
SIGNAL_RANGE = 300  # peak-to-peak PCM16 sample counts
QUIET_AFTER = 1.0  # seconds without a strong enough chunk
TARGET_PEAK = 4096
MAX_GAIN = 32
STARTUP_WINDOW = RATE // 40  # 25 ms
STARTUP_LIMIT = RATE // 4
HIGH_PASS_ALPHA = math.exp(-math.tau * 80 / RATE)
RECORD = ("pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16", "-")


class DictationError(RuntimeError):
    pass


def microphones_from_dump(objects) -> list[dict]:
    """Extract only capture devices and the live default from a PipeWire dump."""
    if not isinstance(objects, list):
        raise ValueError("PipeWire dump is not an array")
    default_name = None
    sources = {}
    for obj in objects:
        if not isinstance(obj, dict):
            continue
        info = obj.get("info")
        props = info.get("props") if isinstance(info, dict) else None
        if not isinstance(props, dict):
            props = {}
        if obj.get("type") == "PipeWire:Interface:Metadata":
            # Only the live audio default, never the configured (possibly offline) one.
            metadata_props = obj.get("props")
            entries = obj.get("metadata")
            if (not isinstance(metadata_props, dict) or metadata_props.get("metadata.name") != "default"
                    or not isinstance(entries, list)):
                continue
            for item in entries:
                if not isinstance(item, dict) or item.get("key") != "default.audio.source" or item.get("subject") != 0:
                    continue
                value = item.get("value")
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        continue
                if isinstance(value, dict) and isinstance(value.get("name"), str):
                    default_name = value["name"]
        if obj.get("type") != "PipeWire:Interface:Node" or props.get("media.class") != "Audio/Source":
            continue
        name = props.get("node.name")
        if not isinstance(name, str) or not name or name.startswith("-") or name.lower().endswith(".monitor"):
            continue
        if any(ord(char) < 32 or ord(char) == 127 for char in name):
            continue
        if str(props.get("stream.monitor", "")).lower() == "true" or str(props.get("node.monitor", "")).lower() == "true":
            continue
        description = props.get("node.description") or props.get("node.nick")
        if not isinstance(description, str) or not description.strip():
            description = name
        sources[name] = description
    return [
        {"name": name, "description": desc, "default": name == default_name}
        for name, desc in sorted(sources.items(), key=lambda item: (item[1].casefold(), item[0]))
    ]


def list_microphones() -> list[dict]:
    try:
        result = subprocess.run(
            ["/usr/bin/pw-dump"], capture_output=True, text=True, check=True, timeout=5
        )
        return microphones_from_dump(json.loads(result.stdout))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise DictationError("Could not list PipeWire microphones. Check your audio connection and try again.") from exc


def mic_status(state: str) -> None:
    print(f"mic:{state}", file=sys.stderr, flush=True)


def pcm_samples(pcm: bytes | bytearray) -> array:
    samples = array("h")
    samples.frombytes(pcm)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


def remove_startup_offset(samples: array, peak: int) -> bool:
    if peak < TARGET_PEAK:
        return False
    # Capture can begin with padding or quiet noise. Look for the first
    # strong sample near startup and require a sustained, mostly DC offset.
    start = next((i for i, sample in enumerate(samples[:STARTUP_LIMIT]) if abs(sample) >= TARGET_PEAK), None)
    if start is None:
        return False
    window = samples[start:start + STARTUP_WINDOW]
    if len(window) < STARTUP_WINDOW:
        return False
    mean = abs(sum(window) / len(window))
    if mean < peak * 0.75 or max(window) - min(window) > mean * 0.35:
        return False

    # Initializing from the offset itself avoids adding an artificial
    # impulse at the start of the recording.
    previous = samples[start]
    samples[start] = 0
    filtered = 0.0
    for i in range(start + 1, len(samples)):
        current = samples[i]
        filtered = HIGH_PASS_ALPHA * (filtered + current - previous)
        samples[i] = max(-32768, min(32767, round(filtered)))
        previous = current
    return True


def prepare_microphone_audio(pcm: bytes) -> bytes:
    if len(pcm) < RATE * 2 // 10:
        raise DictationError("Wait until Freefall shows Listening, then speak before finishing dictation.")
    samples = pcm_samples(pcm)
    low, high = min(samples), max(samples)
    filtered = remove_startup_offset(samples, max(abs(low), abs(high)))
    if filtered:
        low, high = min(samples), max(samples)
    if high - low <= 1:
        raise DictationError("The microphone picked up no sound. Check the input device, mute and input volume.")
    peak = max(abs(low), abs(high))
    if peak >= TARGET_PEAK and not filtered:
        return pcm
    # Leave headroom and bound amplification so a weak signal stays in range.
    if peak < TARGET_PEAK:
        gain = min(MAX_GAIN, TARGET_PEAK / peak)
        samples = array("h", (round(sample * gain) for sample in samples))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def collect(control, audio, seconds=LIMIT, *, report_level=False) -> bytes | None:
    deadline = time.monotonic() + seconds
    pcm = bytearray()
    last_signal = None
    level = None
    with selectors.DefaultSelector() as selector:
        selector.register(control, selectors.EVENT_READ, "control")
        selector.register(audio, selectors.EVENT_READ, "audio")
        while len(pcm) < MAX_BYTES:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            events = selector.select(left)
            stop = False
            for key, _ in events:
                if key.data == "control":
                    message = os.read(key.fd, 4096)
                    if not message:
                        return None
                    stop = b"\n" in message
                else:
                    chunk = os.read(key.fd, min(16384, MAX_BYTES - len(pcm)))
                    if not chunk:
                        raise DictationError("The microphone stream ended. Check the input device and try again.")
                    start = len(pcm) & ~1
                    pcm.extend(chunk)
                    if report_level:
                        samples = pcm_samples(pcm[start:len(pcm) & ~1])
                        if samples:
                            now = time.monotonic()
                            if last_signal is None:
                                mic_status("ready")
                                last_signal = now
                            if max(samples) - min(samples) >= SIGNAL_RANGE:
                                last_signal = now
                                if level != "signal":
                                    mic_status("signal")
                                    level = "signal"
                            elif now - last_signal >= QUIET_AFTER and level != "quiet":
                                mic_status("quiet")
                                level = "quiet"
            if stop:
                break
    return bytes(pcm[:len(pcm) - len(pcm) % 2])


def record(mic: str | None = None) -> bytes | None:
    command = RECORD
    if mic is not None:
        if not any(device["name"] == mic for device in list_microphones()):
            raise DictationError("The selected microphone is unavailable. Reconnect it or choose another microphone.")
        command = (
            *RECORD[:-1], "--target", mic,
            "--properties", "{ node.dont-fallback = true node.dont-reconnect = true }",
            RECORD[-1],
        )
    try:
        proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise DictationError("Could not start PipeWire's pw-record.") from exc
    try:
        assert proc.stdout is not None
        return collect(sys.stdin, proc.stdout, report_level=True)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        assert proc.stdout is not None
        proc.stdout.close()


def garbled_transcript(text: str) -> bool:
    if "\ufffd" in text:
        return True
    # Keep combining marks for scripts that use them within words.
    words = "".join(
        char if char.isalnum() or unicodedata.category(char).startswith("M") else " "
        for char in unicodedata.normalize("NFC", text.casefold())
    ).split()
    # A word or short phrase repeated five times in succession is a
    # common decoder loop. Match it anywhere, including after a valid prefix.
    for width in range(1, 5):
        matching = 0
        for i in range(width, len(words)):
            matching = matching + 1 if words[i] == words[i - width] else 0
            if matching >= 4 * width:
                return True
    return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wav", help="Transcribe a 16-bit PCM WAV file instead of recording.")
    source.add_argument("--list-mics", action="store_true", help="List available PipeWire microphones as JSON.")
    source.add_argument("--mic", help="Record from the named PipeWire microphone.")
    args = parser.parse_args(argv)
    try:
        if args.list_mics:
            print(json.dumps(list_microphones(), ensure_ascii=False))
            return 0
        pcm, rate = read_wav(args.wav) if args.wav else (record(args.mic) if args.mic is not None else record(), RATE)
        if pcm is None:
            return 1
        if not pcm:
            raise DictationError("No microphone audio was captured.")
        if len(pcm) > rate * LIMIT * 2:
            raise DictationError("Audio exceeds the 30-second dictation limit.")
        if not args.wav:
            pcm = prepare_microphone_audio(pcm)
            mic_status("transcribing")
            model = LocalTranscription("whisper:small", language_hint="en")
        else:
            model = LocalTranscription("whisper:small")
        transcript = asyncio.run(model.transcribe(pcm, rate))
        transcript = " ".join(transcript.split())
        if not transcript:
            if not args.wav:
                raise DictationError("No speech was recognized. Speak a little louder or check the microphone input volume.")
            raise DictationError("No speech was recognized.")
        if not args.wav and garbled_transcript(transcript):
            raise DictationError("Freefall could not recognize that clearly. Try dictating again.")
    except DictationError as exc:
        print(exc, file=sys.stderr)
        return 1
    except LocalSpeechError:
        print("Local transcription failed. Check that whisper:small is installed.", file=sys.stderr)
        return 1
    except (OSError, ValueError, EOFError):
        print("Could not read the audio input.", file=sys.stderr)
        return 1
    except RuntimeError:
        print("Could not transcribe the audio locally.", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    print(transcript)
    return 0


def cancel(_signum, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, cancel)
    sys.exit(main())
