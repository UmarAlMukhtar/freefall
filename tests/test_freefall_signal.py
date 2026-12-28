import importlib.util
from pathlib import Path
from unittest.mock import MagicMock, patch
import unittest


LISTENER = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/listener.py"
spec = importlib.util.spec_from_file_location("freefall_signal_listener", LISTENER)
listener = importlib.util.module_from_spec(spec)
spec.loader.exec_module(listener)


class MicrophoneSignalTests(unittest.TestCase):
    def read_frames(self, frames):
        stream = MagicMock()
        with patch.object(listener.threading.Thread, "start"):
            reader = listener.MicrophoneReader(stream)

        chunks = iter(frames)

        def read(_size):
            try:
                return next(chunks)
            except StopIteration:
                reader.stopped.set()
                return b""

        stream.read.side_effect = read
        events = []
        with (
            patch.object(listener.selectors, "DefaultSelector") as selector,
            patch.object(listener.time, "monotonic", side_effect=(i / 50 for i in range(len(frames) + 1))),
            patch.object(listener, "emit", side_effect=lambda event: events.append((event, reader.frames.qsize()))),
        ):
            selector.return_value.__enter__.return_value.select.return_value = [True]
            reader.read()

        self.assertFalse(reader.failed.is_set())
        self.assertEqual(reader.frames.qsize(), len(frames))
        return events

    def test_exact_eight_second_threshold_and_heartbeat(self):
        silence = listener.ZERO_FRAME
        events = self.read_frames([silence] * 400)
        self.assertEqual([index for event, index in events if event == "signal_lost"], [400])
        self.assertEqual([index for event, index in events if event == "heartbeat"], [100, 200, 300, 400])

    def test_quiet_nonzero_input_interrupts_silence(self):
        silence = listener.ZERO_FRAME
        quiet = b"\x01\x00" + silence[2:]
        events = self.read_frames([silence] * 399 + [quiet] + [silence] * 399)
        self.assertFalse(any(event.startswith("signal_") for event, _ in events))

    def test_loss_and_recovery_emit_once_per_transition(self):
        silence = listener.ZERO_FRAME
        quiet = b"\xff\xff" + silence[2:]
        events = self.read_frames([silence] * 450 + [quiet] * 5 + [silence] * 450 + [quiet] * 5)
        self.assertEqual(
            [(event, index) for event, index in events if event.startswith("signal_")],
            [("signal_lost", 400), ("signal_restored", 451), ("signal_lost", 855), ("signal_restored", 906)],
        )
