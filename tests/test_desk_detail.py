import io

import pytest

from freefall.providers.desk_detail import readout_detail
from freefall.types import Frame

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")


def make_frame(dark=False, x=80, y=100, second=False, caret=True, size=(640, 360)):
    bg, fg = (20, 245) if dark else (245, 20)
    image = Image.new("L", size, bg)
    draw = ImageDraw.Draw(image)
    for cx, cy in [(x, y), *([(x + 220, y + 100)] if second else [])]:
        if caret:
            draw.rectangle((cx, cy - 13, cx + 1, cy + 12), fill=fg)
        draw.rectangle((cx - 13, cy - 6, cx - 7, cy + 6), outline=fg, width=2)
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=95)
    return Frame(buf.getvalue(), *size, 7.0)


@pytest.mark.parametrize("dark, x, y", [(True, 80, 100), (False, 420, 240)])
def test_readout_caret_detail(dark, x, y):
    original = make_frame(dark, x, y)
    detail = readout_detail(original, "Task: What number is displayed?")
    assert detail is not None
    assert detail.width >= detail.height * 3 and detail.width < original.width
    assert detail.t == original.t and detail.label == "same-screen readout detail"


def test_readout_no_caret_ambiguous_and_malformed():
    task = "Task: What is the visible value?"
    assert readout_detail(make_frame(second=True), task) is None
    assert readout_detail(make_frame(caret=False), task) is None
    assert readout_detail(Frame(b"bad", 640, 360, 0), task) is None
    assert readout_detail(make_frame(), "Task: Click the other button") is None


@pytest.mark.parametrize(
    "dark, size, position",
    [
        (False, (1920, 1080), (1550, 800)),
        (True, (1920, 1200), (550, 700)),
        (False, (1080, 2400), (450, 1950)),
    ],
)
def test_large_readout_caret(dark, size, position):
    frame = make_frame(dark, *position, size=size)
    assert readout_detail(frame, "Task: What number is displayed?") is not None


@pytest.mark.parametrize("size", [(1921, 1080), (1080, 2401), (1920, 1800)])
def test_readout_resolution_limits(size):
    frame = make_frame(size=size)
    assert readout_detail(frame, "Task: What number is displayed?") is None


def test_readout_pathological_streaks_return_no_crop():
    image = Image.new("L", (1920, 1200), 245)
    draw = ImageDraw.Draw(image)
    for x in range(10, 1900, 8):
        for y in range(10, 1180, 36):
            draw.rectangle((x, y, x + 1, y + 24), fill=20)
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=95)
    assert readout_detail(Frame(buf.getvalue(), 1920, 1200, 0), "Task: What number is displayed?") is None
