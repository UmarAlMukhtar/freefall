"""The Linux dictation helper can be exercised without the microphone or model."""

import importlib.util
import json
import math
import os
import struct
import subprocess
from pathlib import Path

import pytest

from freefall.audio.sources import write_wav

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/dictate.py"
_spec = importlib.util.spec_from_file_location("linux_dictate", SCRIPT)
assert _spec and _spec.loader
dictate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dictate)


def test_collect_stops_on_newline():
    control, send = os.pipe()
    audio, write_audio = os.pipe()
    try:
        os.write(write_audio, b"\x01\x00")
        os.write(send, b"\n")
        assert dictate.collect(control, audio) == b"\x01\x00"
    finally:
        for fd in (control, send, audio, write_audio):
            os.close(fd)


def test_collect_cancels_on_eof_and_times_out_on_stall():
    control, send = os.pipe()
    audio, write_audio = os.pipe()
    try:
        assert dictate.collect(control, audio, seconds=0.01) == b""
        os.close(send)
        send = None
        assert dictate.collect(control, audio) is None
    finally:
        for fd in (control, send, audio, write_audio):
            if fd is not None:
                os.close(fd)


def test_wav_prints_one_transcript_line(monkeypatch, tmp_path, capsys):
    wav = tmp_path / "sample.wav"
    write_wav(wav, b"\x01\x00", 16000)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"
            assert language_hint == ""

        async def transcribe(self, pcm, rate):
            assert (pcm, rate) == (b"\x01\x00", 16000)
            return "  Hello\nworld "

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)
    assert dictate.main(["--wav", str(wav)]) == 0
    assert capsys.readouterr().out == "Hello world\n"


def test_silent_microphone_reports_an_input_problem(monkeypatch, capsys):
    monkeypatch.setattr(dictate, "record", lambda: b"\0\0" * 16_000)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"

        async def transcribe(self, pcm, rate):
            return ""

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)
    assert dictate.main([]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "microphone" in output.err.lower()


def test_short_capture_prompts_waiting_until_listening(monkeypatch, capsys):
    monkeypatch.setattr(dictate, "record", lambda: struct.pack("<hh", 1000, -1000) * 400)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"

        async def transcribe(self, pcm, rate):
            return ""

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)
    assert dictate.main([]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    message = output.err.lower()
    assert "speak" in message
    assert "ready" in message or "listening" in message


@pytest.mark.parametrize(("peak", "quiet"), [(64, True), (12_000, False)])
def test_dictation_boosts_only_quiet_microphone_input(monkeypatch, capsys, peak, quiet):
    pulse = (0, peak // 2, peak, peak // 2, 0, -peak // 2, -peak, -peak // 2)
    pcm = struct.pack("<8h", *pulse) * 2_000
    monkeypatch.setattr(dictate, "record", lambda: pcm)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"

        async def transcribe(self, submitted_pcm, rate):
            assert rate == 16_000
            assert len(submitted_pcm) == len(pcm)
            if quiet:
                samples = tuple(sample for (sample,) in struct.iter_unpack("<h", submitted_pcm))
                boosted_peak = max(samples)
                assert peak < boosted_peak <= peak * 32
                assert min(samples) == -boosted_peak
                assert samples[0] == 0
            else:
                assert submitted_pcm == pcm
            return "A test transcript"

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)
    assert dictate.main([]) == 0
    assert capsys.readouterr().out == "A test transcript\n"


def test_microphone_startup_offset_does_not_mask_later_quiet_speech(monkeypatch, capsys):
    sample_rate = 16_000
    speech_start = 24_000
    quiet_peak = 60
    samples = [
        round(
            14_000 * math.exp(-index / (sample_rate * 0.14))
            + 40
            + (quiet_peak * math.sin(math.tau * 500 * index / sample_rate) if index >= speech_start else 0)
        )
        for index in range(2 * sample_rate)
    ]
    pcm = struct.pack(f"<{len(samples)}h", *samples)
    monkeypatch.setattr(dictate, "record", lambda: pcm)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"

        async def transcribe(self, submitted_pcm, rate):
            assert rate == sample_rate
            assert len(submitted_pcm) == len(pcm)
            prepared = tuple(sample for (sample,) in struct.iter_unpack("<h", submitted_pcm))
            startup_peak = max(abs(sample) for sample in prepared[:sample_rate // 4])
            assert startup_peak < 7_000
            speech = prepared[speech_start:]
            assert max(speech) - min(speech) > 2 * quiet_peak
            assert max(map(abs, prepared)) < 32_767
            return "A test transcript"

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)
    assert dictate.main([]) == 0
    assert capsys.readouterr().out == "A test transcript\n"


def use_microphone_transcript(monkeypatch, transcript, *, expected_language=None):
    pcm = struct.pack("<8h", 0, 6000, 12000, 6000, 0, -6000, -12000, -6000) * 2_000
    monkeypatch.setattr(dictate, "record", lambda: pcm)

    class Transcription:
        def __init__(self, spec, language_hint=""):
            assert spec == "whisper:small"
            if expected_language is not None:
                assert language_hint == expected_language

        async def transcribe(self, submitted_pcm, rate):
            assert rate == 16_000
            assert submitted_pcm == pcm
            return transcript

    monkeypatch.setattr(dictate, "LocalTranscription", Transcription)


def test_microphone_uses_english_language_hint(monkeypatch, capsys):
    transcript = "Open Calculator and add two plus two."
    use_microphone_transcript(monkeypatch, transcript, expected_language="en")
    assert dictate.main([]) == 0
    assert capsys.readouterr().out == transcript + "\n"


@pytest.mark.parametrize(
    "transcript",
    [
        "Open Calculator and add proof " + "చేయండి " * 30,
        "Open Calculator. " + "Now, NOW! now. " * 10,
        "Open Calculator. " + "add two, ADD TWO! Add two. " * 10,
        "Open Calcu\ufffdlator and add two.",
    ],
    ids=["telugu-word-loop", "punctuated-word-loop", "punctuated-phrase-loop", "replacement-character"],
)
def test_microphone_rejects_garbled_transcript_without_partial_command(monkeypatch, capsys, transcript):
    use_microphone_transcript(monkeypatch, transcript)
    assert dictate.main([]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    message = output.err.lower()
    assert "retry" in message or "again" in message


@pytest.mark.parametrize(
    "transcript",
    [
        "No, no, wait. Open Calculator.",
        "Please open José's café notes.",
        "Calculate 2 + 2 = 4.",
        "Find the Hyprland settings for Anjali.",
        "Open Calculator and add two plus two.",
    ],
)
def test_microphone_preserves_valid_transcripts(monkeypatch, capsys, transcript):
    use_microphone_transcript(monkeypatch, transcript)
    assert dictate.main([]) == 0
    assert capsys.readouterr().out == transcript + "\n"


def pipewire_node(name, media_class="Audio/Source", **properties):
    return {
        "type": "PipeWire:Interface:Node",
        "info": {"props": {"node.name": name, "media.class": media_class, **properties}},
    }


@pytest.mark.parametrize("metadata_value", [{"name": "usb.mic"}, '{"name":"usb.mic"}'])
def test_list_microphones_filters_nodes_and_finds_live_default(monkeypatch, capsys, metadata_value):
    dump = [
        pipewire_node("usb.mic", **{"node.description": "USB microphone"}),
        pipewire_node("internal.mic", **{"node.nick": "Built-in microphone"}),
        pipewire_node("output", "Audio/Sink"),
        pipewire_node("output.monitor"),
        pipewire_node("monitor", **{"stream.monitor": True}),
        pipewire_node(None),
        pipewire_node(""),
        pipewire_node("--bad"),
        None,
        {"type": "PipeWire:Interface:Node", "info": {"props": []}},
        {
            "type": "PipeWire:Interface:Metadata",
            "props": {"metadata.name": "default"},
            "metadata": [
                {"subject": 0, "key": "default.audio.source", "value": metadata_value},
                {"subject": 0, "key": "default.configured.audio.source", "value": {"name": "internal.mic"}},
            ],
        },
    ]

    def run(command, **kwargs):
        assert command == ["/usr/bin/pw-dump"]
        assert kwargs == {"capture_output": True, "text": True, "check": True, "timeout": 5}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(dump))

    monkeypatch.setattr(dictate.subprocess, "run", run)
    assert dictate.main(["--list-mics"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == [
        {"name": "internal.mic", "description": "Built-in microphone", "default": False},
        {"name": "usb.mic", "description": "USB microphone", "default": True},
    ]
    assert output.err == ""


@pytest.mark.parametrize("stdout", ["malformed", "{}"])
def test_list_microphones_fails_without_dump_output(monkeypatch, capsys, stdout):
    monkeypatch.setattr(dictate.subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=stdout))
    assert dictate.main(["--list-mics"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "Could not list PipeWire microphones" in output.err


def test_named_microphone_cannot_silently_fall_back(monkeypatch, capsys):
    monkeypatch.setattr(dictate, "list_microphones", lambda: [])
    monkeypatch.setattr(dictate.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("Recording must not start"))
    assert dictate.main(["--mic", "missing.mic"]) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "selected microphone is unavailable" in output.err


def test_record_targets_the_selected_microphone(monkeypatch):
    import io

    chosen = "usb microphone with spaces"
    monkeypatch.setattr(dictate, "list_microphones", lambda: [{"name": chosen}])
    captured = []

    class Process:
        stdout = io.BytesIO(b"")

        def poll(self):
            return 0

    def popen(command, **kwargs):
        captured.append(command)
        return Process()

    monkeypatch.setattr(dictate.subprocess, "Popen", popen)
    monkeypatch.setattr(dictate, "collect", lambda *a, **kw: b"fixture")
    assert dictate.record(chosen) == b"fixture"
    command = captured[0]
    assert command[command.index("--target") + 1] == chosen
    assert "node.dont-fallback = true" in command[command.index("--properties") + 1]
    assert "node.dont-reconnect = true" in command[command.index("--properties") + 1]
    assert command[-1] == "-"
