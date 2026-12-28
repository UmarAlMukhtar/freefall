"""Tests for alternate OCR segmentation of an approved window crop."""

import importlib.util
import io
from pathlib import Path
import sys
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from freefall.providers import desk_grounding, desk_local


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
SPEC = importlib.util.spec_from_file_location("freefall_visual_ocr", VOICE / "visual_target.py")
assert SPEC is not None and SPEC.loader is not None
visual = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = visual
SPEC.loader.exec_module(visual)


@pytest.fixture
def jpeg():
    with Image.new("RGB", (400, 200), "white") as image:
        output = io.BytesIO()
        image.save(output, "JPEG")
        return output.getvalue()


@pytest.fixture
def passes(monkeypatch):
    sparse = Mock(return_value=())
    block = Mock(return_value=())
    guess = AsyncMock(return_value=None)
    monkeypatch.setattr(desk_grounding, "read_frame", sparse)
    monkeypatch.setattr(visual, "_model_guess", guess)
    return sparse, block, guess


ATLAS = desk_grounding.TextLine("Atlas", 98, (100, 60, 147, 78))
MAPS = desk_grounding.TextLine("Maps", 97, (152, 60, 197, 78))
DELETE = desk_grounding.TextLine("Delete", 98, (126, 90, 165, 108))


def test_matching_second_pass_reuses_exact_frame(jpeg, passes):
    sparse, block, guess = passes
    sparse.return_value = (desk_grounding.TextLine("Atlas", 98, (300, 60, 351, 78)),)
    block.return_value = (ATLAS, MAPS)
    result = visual._find_local(jpeg, "Atlas Maps", read_block_words=block)
    frame = sparse.call_args.args[0]
    sparse.assert_called_once_with(frame, words=True)
    block.assert_called_once_with(frame)
    assert block.call_args.args[0] is frame
    assert result == visual.Candidate(0.37125, 0.345, "Atlas Maps", (0.25, 0.3, 0.4925, 0.39))
    guess.assert_not_called()


@pytest.mark.parametrize(
    "words",
    [
        (
            ATLAS,
            MAPS,
            desk_grounding.TextLine("Atlas", 98, (300, 60, 343, 78)),
            desk_grounding.TextLine("Maps", 96, (349, 60, 394, 78)),
        ),
        (desk_grounding.TextLine("Atlas", 75, ATLAS.box), MAPS),
    ],
)
def test_existing_evidence_cannot_be_replaced(jpeg, passes, words):
    sparse, block, guess = passes
    sparse.return_value = words
    block.return_value = (ATLAS, MAPS)
    assert visual._find_local(jpeg, "Atlas Maps", read_block_words=block) is None
    block.assert_not_called()
    guess.assert_not_called()


@pytest.mark.parametrize("blocked_pass", ["sparse", "block", "block_low_confidence"])
def test_second_pass_preserves_refusals(jpeg, passes, blocked_pass):
    sparse, block, guess = passes
    block.return_value = (ATLAS, MAPS)
    if blocked_pass == "sparse":
        sparse.return_value = (DELETE,)
    elif blocked_pass == "block":
        block.return_value += (DELETE,)
    else:
        block.return_value = (desk_grounding.TextLine("Atlas", 75, ATLAS.box), MAPS)
    assert visual._find_local(jpeg, "Atlas Maps", read_block_words=block) is None
    block.assert_called_once()
    guess.assert_not_called()


def test_direct_calls_keep_sparseness(jpeg, passes):
    _, block, guess = passes
    assert visual._find_local(jpeg, "Atlas Maps") is None
    block.assert_not_called()
    guess.assert_awaited_once()
    assert guess.call_args.kwargs == {}


def test_block_words_protect_model_fallback(jpeg, monkeypatch):
    monkeypatch.setattr(desk_grounding, "read_frame", Mock(return_value=()))
    monkeypatch.setattr(visual, "_has_local_feature", lambda *args: True)
    monkeypatch.setattr(visual, "_repeated_feature", lambda *args: False)
    complete = AsyncMock(return_value={"visible": True, "x": 37, "y": 34})
    monkeypatch.setattr(desk_local, "_complete", complete)
    assert visual._find_local(jpeg, "Atlas Maps", read_block_words=lambda frame: (DELETE,)) is None
    complete.assert_awaited_once()


def test_segmentation_setting_is_restored_after_error(monkeypatch):
    original = desk_grounding._SPARSE_TEXT

    def fail(frame, *, words):
        assert frame == "scoped frame"
        assert words
        assert desk_grounding._SPARSE_TEXT == 6
        raise RuntimeError("synthetic OCR failure")

    monkeypatch.setattr(desk_grounding, "read_frame", fail)
    with pytest.raises(RuntimeError, match="synthetic OCR failure"):
        visual._read_block_words("scoped frame")
    assert desk_grounding._SPARSE_TEXT == original
