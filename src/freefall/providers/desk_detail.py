"""Optional focused readout crop from an existing, approved screen frame."""

from __future__ import annotations

import io
import re

from ..types import Frame

_READOUT = re.compile(
    r"\b(?:number|digit|typed|typing|text|field|readout|result|amount|value|display(?:ed)?|entered)\b", re.I
)
_DIRECT_NUMBER = re.compile(
    r"(?:Task|User asks): (?:what|which) (?P<kind>digit|number) is "
    r"(?:displayed|shown|in (?:the )?(?:(?:calculator|result|numeric) )?(?:display|readout))"
    r"(?: on (?:my|the|this) (?:screen|display))?[.?!]*",
    re.I,
)
_RUN = re.compile(rb"\xff{15,48}")
_MAX_STREAKS = 8000
_MAX_PLAUSIBLE = 250


def readout_detail(frame: Frame, context: str) -> Frame | None:
    """Return one magnified detail only for a high-confidence isolated caret.

    No screen capture or OCR occurs here. The original approved frame always
    remains available to the caller. Ambiguous candidates simply do not crop.
    """
    task = context.splitlines()[0] if context else ""
    if not _READOUT.search(task) or not (
        100 <= frame.width <= 1920 and 100 <= frame.height <= 2400 and frame.width * frame.height <= 3_000_000
    ):
        return None
    if len(frame.jpeg) > 3_000_000:
        return None
    try:
        from PIL import Image, ImageChops

        with Image.open(io.BytesIO(frame.jpeg)) as source:
            if source.size != (frame.width, frame.height):
                return None
            image = source.convert("RGB")
        gray = image.convert("L")
        width, height = gray.size
        center = gray.crop((4, 0, width - 4, height))
        left = gray.crop((0, 0, width - 8, height))
        right = gray.crop((8, 0, width, height))
        contrast = ImageChops.lighter(ImageChops.difference(center, left), ImageChops.difference(center, right))
        mask = contrast.point(lambda p: 255 if p >= 125 else 0)
        # Scan vertical streaks efficiently in compact C-backed byte strings.
        columns = mask.transpose(Image.Transpose.TRANSPOSE).tobytes()
        pixels = gray.load()
        candidates = []
        plausible = []
        streaks = 0
        for x in range(8, width - 8):
            column = columns[(x - 4) * height : (x - 3) * height]
            for run in _RUN.finditer(column):
                streaks += 1
                if streaks > _MAX_STREAKS:
                    return None
                top, bottom = run.span()
                if (
                    top < 8
                    or bottom + 8 >= height
                    or top
                    and column[top - 1] == 255
                    or bottom < height
                    and column[bottom] == 255
                ):
                    continue
                if not 18 <= bottom - top <= 40:
                    continue
                plausible.append((x, top, bottom))
                if len(plausible) > _MAX_PLAUSIBLE:
                    return None
        # Only examine surrounding glyph neighborhoods after the cheap scan
        # has established a manageable number of possible caret strokes.
        for x, top, bottom in plausible:
            middle = (top + bottom) // 2
            # The stroke must remain one polarity across its full height,
            # on a relatively uniform background to at least one side.
            c = [pixels[x, y] for y in range(top, bottom)]
            if max(c) - min(c) > 65:
                continue
            sides = [[pixels[x + delta, y] for y in range(top, bottom)] for delta in (-4, 4)]
            if not any(
                max(side) - min(side) <= 45 and abs(sum(side) / len(side) - sum(c) / len(c)) >= 120 for side in sides
            ):
                continue
            # A nearby short text-like glyph cluster must appear between
            # the caret's endpoints, with quiet space above and below.
            background = max(sides, key=lambda side: abs(sum(side) / len(side) - sum(c) / len(c)))
            bg = sum(background) / len(background)

            def foreground(px, py, bg=bg):
                return abs(pixels[px, py] - bg) > 65

            span = range(max(0, x - 34), min(width, x + 35))
            near = sum(foreground(px, py) for px in span if abs(px - x) > 3 for py in range(middle - 8, middle + 9))
            outside = sum(
                foreground(px, py)
                for px in span
                if abs(px - x) > 3
                for py in (top - 5, top - 4, bottom + 4, bottom + 5)
            )
            if 7 <= near <= 260 and outside <= 8:
                candidates.append((x, middle, bottom - top))
        if not candidates:
            return None
        x, y, length = candidates[0]
        if any(abs(cx - x) > 4 or abs(cy - y) > 4 for cx, cy, _ in candidates):
            return None
        # Preserve a little surrounding interface context and render the
        # small readout more prominently without enlarging the whole screen.
        crop_height = max(48, length * 3)
        crop_width = min(width, crop_height * 4)
        left = min(max(0, x - crop_width // 2), width - crop_width)
        top = min(max(0, y - crop_height // 2), height - crop_height)
        detail = image.crop((left, top, left + crop_width, top + crop_height))
        detail.thumbnail((640, 240), Image.Resampling.LANCZOS)
        output = io.BytesIO()
        detail.save(output, "JPEG", quality=90)
        return Frame(
            output.getvalue(),
            detail.width,
            detail.height,
            frame.t,
            seq=frame.seq,
            label="same-screen readout detail",
            meta={"caret_px": (x - left, y - top, length)},
        )
    except (ImportError, OSError, ValueError, RuntimeError, TypeError, IndexError):
        return None


def direct_number_request(context: str) -> str | None:
    """Limit a standalone OCR answer to explicit visible numeric readouts."""
    task = context.splitlines()[0] if context else ""
    match = _DIRECT_NUMBER.fullmatch(task)
    return match["kind"].casefold() if match else None
