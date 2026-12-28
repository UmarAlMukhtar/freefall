"""Optional local OCR for scoped evidence from an already approved frame."""

from __future__ import annotations

import ctypes
import ctypes.util
import io
import re
from dataclasses import dataclass
from functools import lru_cache
from math import isfinite

from .base import Frame
from .desk_layout import _SCREEN, _table

_MAX_OCR_PIXELS = 2_000_000
_MAX_OCR_BYTES = 96 * 1024
_OCR_DEADLINE_MS = 450
_MIN_CONFIDENCE = 91.0
_SINGLE_LINE = 7
_SPARSE_TEXT = 11
_NUMBER = re.compile(r"[−+\-]?[0-9]{1,15}(?:[.,][0-9]{1,15})?")
_STATUS_QUESTION = re.compile(
    r"(?:Task|User asks): (?:which|what) (?P<noun>[a-z]+(?: [a-z]+){0,2}) (?:is|are) "
    r"(?:currently )?(?P<state>shown|displayed|selected|active)"
    r"(?: on (?:the|my|this) (?:screen|display))?[.?!]*",
    re.I,
)
_STATUS_PREFIX = {
    "shown": re.compile(r"^(?:currently )?(?:showing|displaying)\b", re.I),
    "displayed": re.compile(r"^(?:currently )?(?:showing|displaying)\b", re.I),
    "selected": re.compile(r"^(?:currently )?selected\b", re.I),
    "active": re.compile(r"^(?:currently )?active\b", re.I),
}
_ATTRIBUTE_GOAL = re.compile(
    r"(?:(?:narrow|filter)(?: [\w-]+){0,8} to|(?:show|display|select|choose|view|list)(?: me)?)"
    r"(?: (?:only|the|all)){0,2} (?P<target>[\w -]{1,70})",
    re.I,
)
_ATTRIBUTE_NOUNS = {
    "item",
    "items",
    "group",
    "groups",
    "entry",
    "entries",
    "option",
    "options",
    "ticket",
    "tickets",
    "record",
    "records",
    "request",
    "requests",
    "task",
    "tasks",
    "issue",
    "issues",
    "product",
    "products",
    "message",
    "messages",
    "file",
    "files",
    "view",
    "views",
}
_NON_ATTRIBUTE_WORDS = _ATTRIBUTE_NOUNS | {"a", "an", "the", "all", "is", "are", "currently", "only", "showing"}
_STATUS_SYNONYMS = {
    "in stock": "available",
    "out of stock": "not available",
    "sold out": "not available",
}
_ATTRIBUTE_NEGATION = re.compile(r"^(?:un|non-?)([a-z]{3,})$|^in([a-z]+(?:able|ible|ive|plete))$")


@dataclass(frozen=True)
class TextLine:
    text: str
    confidence: float
    box: tuple[int, int, int, int]


@lru_cache(maxsize=1)
def _tesseract():
    """Bind the installed stable Tesseract C ABI when available."""
    ptr, integer = ctypes.c_void_p, ctypes.c_int
    functions = {
        "TessBaseAPICreate": (ptr, ()),
        "TessBaseAPIDelete": (None, (ptr,)),
        "TessBaseAPIInit3": (integer, (ptr, ctypes.c_char_p, ctypes.c_char_p)),
        "TessBaseAPISetPageSegMode": (None, (ptr, integer)),
        "TessBaseAPISetImage": (None, (ptr, ctypes.c_char_p, integer, integer, integer, integer)),
        "TessBaseAPISetSourceResolution": (None, (ptr, integer)),
        "TessBaseAPIRecognize": (integer, (ptr, ptr)),
        "TessBaseAPIGetTsvText": (ptr, (ptr, integer)),
        "TessDeleteText": (None, (ptr,)),
        "TessMonitorCreate": (ptr, ()),
        "TessMonitorDelete": (None, (ptr,)),
        "TessMonitorSetDeadlineMSecs": (None, (ptr, integer)),
    }
    try:
        name = ctypes.util.find_library("tesseract")
        if not name:
            return None
        lib = ctypes.CDLL(name)
        for name, (result, arguments) in functions.items():
            function = getattr(lib, name)
            function.restype = result
            function.argtypes = arguments
        return lib
    except (AttributeError, OSError):
        return None


def _ocr_lines(tsv: str, width: int, height: int, *, words: bool = False) -> tuple[TextLine, ...]:
    lines: dict[tuple[str, ...], list[TextLine]] = {}
    for row in tsv.splitlines():
        fields = row.split("\t")
        if len(fields) != 12 or fields[0] != "5":
            continue
        x, y, w, h = map(int, fields[6:10])
        confidence, text = float(fields[10]), fields[11]
        if not (0 <= x < x + w <= width and 0 <= y < y + h <= height and 0 < len(text) <= 100 and text.isprintable()):
            continue
        if not isfinite(confidence) or not 0 <= confidence <= 100:
            continue
        key = tuple(fields[1:5])
        lines.setdefault(key, []).append(TextLine(text, confidence, (x, y, x + w, y + h)))
    if words:
        return tuple(word for row in lines.values() for word in row)
    results = []
    for row in lines.values():
        text = " ".join(word.text for word in row)
        confidence = min(word.confidence for word in row)
        if 0 < len(text) <= 100:
            left, top, right, bottom = zip(*(word.box for word in row))
            results.append(TextLine(text, confidence, (min(left), min(top), max(right), max(bottom))))
    return tuple(results)


def read_frame(frame: Frame, *, single_line: bool = False, words: bool = False) -> tuple[TextLine, ...]:
    """Read printed pixels in memory. Return no evidence if OCR is unavailable."""
    width, height = frame.width, frame.height
    if not (0 < width * height <= _MAX_OCR_PIXELS and 0 < len(frame.jpeg) <= 3_000_000):
        return ()
    lib = _tesseract()
    if lib is None:
        return ()
    handle = monitor = tsv = None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(frame.jpeg)) as source:
            if source.size != (width, height):
                return ()
            gray = source.convert("L").tobytes()
        handle = lib.TessBaseAPICreate()
        if not handle or lib.TessBaseAPIInit3(handle, None, b"eng") != 0:
            return ()
        monitor = lib.TessMonitorCreate()
        if not monitor:
            return ()
        lib.TessBaseAPISetPageSegMode(handle, _SINGLE_LINE if single_line else _SPARSE_TEXT)
        lib.TessBaseAPISetImage(handle, gray, width, height, 1, width)
        lib.TessBaseAPISetSourceResolution(handle, 144)
        lib.TessMonitorSetDeadlineMSecs(monitor, _OCR_DEADLINE_MS)
        if lib.TessBaseAPIRecognize(handle, monitor) != 0:
            return ()
        tsv = lib.TessBaseAPIGetTsvText(handle, 0)
        if not tsv:
            return ()
        data = ctypes.string_at(tsv)
        if len(data) > _MAX_OCR_BYTES:
            return ()
        return _ocr_lines(data.decode("utf-8"), width, height, words=words)
    except (ImportError, OSError, RuntimeError, ValueError):
        return ()
    finally:
        if tsv:
            lib.TessDeleteText(tsv)
        if monitor:
            lib.TessMonitorDelete(monitor)
        if handle:
            lib.TessBaseAPIDelete(handle)


def read_number(crop: Frame, *, single_digit: bool = False) -> str | None:
    crop = _only_caret_text(crop) or crop
    lines = read_frame(crop, single_line=True)
    if len(lines) != 1 or lines[0].confidence < _MIN_CONFIDENCE:
        return None
    number = lines[0].text
    if single_digit and len(number) != 1:
        return None
    return number if _NUMBER.fullmatch(number) else None


def _only_caret_text(frame: Frame) -> Frame | None:
    """Remove a detected caret and isolate the continuous neighboring glyphs."""
    marker = frame.meta.get("caret_px")
    if not isinstance(marker, tuple) or len(marker) != 3 or not all(type(x) is int for x in marker):
        return None
    x, y, length = marker
    top = y - length // 2
    bottom = top + length
    if not (4 <= x < frame.width - 4 and 0 <= top < bottom <= frame.height and 18 <= length <= 40):
        return None
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(frame.jpeg)) as source:
            if source.size != (frame.width, frame.height):
                return None
            image = source.convert("L")
        pix = image.load()
        samples = [[pix[col, row] for row in range(top, bottom)] for col in (x - 4, x + 4)]
        background = sum(min(samples, key=lambda values: max(values) - min(values))) // length
        glyphs = []
        for col in range(max(0, x - 150), min(frame.width, x + 151)):
            pixels = sum(abs(pix[col, row] - background) > 75 for row in range(top, bottom))
            if pixels < 2:
                continue
            if abs(col - x) <= 3 and pixels * 5 >= 4 * length:
                for row in range(top, bottom):
                    pix[col, row] = background
            else:
                glyphs.append(col)
        if not glyphs:
            return None
        # Start at the caret and stop at the first gap that separates the
        # text from window chrome or a different row of screen content.
        left = right = x
        for col in reversed([col for col in glyphs if col < x]):
            if left - col > 9:
                break
            left = col
        for col in (col for col in glyphs if col >= x):
            if col - right > 9:
                break
            right = col
        if right - left < 3:
            return None
        cut = image.crop((left, top, right + 1, bottom))
        if background < 128:
            cut = ImageOps.invert(cut)
        scaled = cut.resize((2 * cut.width, 2 * cut.height), Image.Resampling.LANCZOS)
        cut = ImageOps.expand(scaled, border=10, fill=255)
        result = io.BytesIO()
        cut.save(result, "JPEG", quality=94)
        return Frame(result.getvalue(), cut.width, cut.height, frame.t, seq=frame.seq, label="same-screen OCR readout")
    except (ImportError, OSError, ValueError, RuntimeError):
        return None


def _matches_status_noun(text: str, noun: str) -> bool:
    # Accept the noun as written, plus uncomplicated singular/plural forms.
    forms = {noun, noun + "s"}
    if noun.endswith("s"):
        forms.add(noun[:-1])
    return any(re.search(rf"\b{re.escape(form)}\b", text, re.I) for form in forms)


def read_state_line(frame: Frame, context: str) -> str | None:
    """Quote a unique explicit on-screen status that answers the question."""
    task = context.splitlines()[0] if context else ""
    question = _STATUS_QUESTION.fullmatch(task)
    if not question:
        return None
    prefix = _STATUS_PREFIX[question["state"].casefold()]
    matches = {
        line.text
        for line in read_frame(frame)
        if line.confidence >= _MIN_CONFIDENCE
        and prefix.search(line.text)
        and _matches_status_noun(line.text, question["noun"].casefold())
    }
    return next(iter(matches)) if len(matches) == 1 else None


def attribute_objective(request: str) -> str | None:
    """Extract a bounded visible choice objective, without inferring an action."""
    command = _ATTRIBUTE_GOAL.fullmatch(request.casefold().strip().removesuffix("."))
    if command is None:
        return None
    words = command["target"].split()
    if words and words[-1] in _ATTRIBUTE_NOUNS:
        words.pop()
    if not words or len(words) > 4:
        return None
    return " ".join(words)


def _polarities(text: str) -> dict[str, bool]:
    wording = " ".join(text.casefold().split())
    wording = _STATUS_SYNONYMS.get(wording, wording)
    out: dict[str, bool] = {}
    negate = False
    for word in re.findall(r"[a-z]+(?:-[a-z]+)?", wording):
        if word in _NON_ATTRIBUTE_WORDS:
            continue
        if word in {"no", "not", "never"}:
            negate = not negate
            continue
        opposite = _ATTRIBUTE_NEGATION.fullmatch(word)
        root = (opposite[1] or opposite[2]) if opposite else word
        out[root] = negate != bool(opposite)
        negate = False
    return out


def _attribute_compatibility(goal: str, caption: str) -> bool | None:
    request = _polarities(goal)
    visible = _polarities(caption)
    common = request.keys() & visible.keys()
    if not common:
        return None
    return all(request[term] == visible[term] for term in common)


def confirm_attribute(goal: str, selected: str, captions: dict[int, str]) -> int | None:
    """Check a model's exact caption against independently visible polarity."""
    ids = [control for control, text in captions.items() if text == selected]
    if len(ids) != 1:
        return None
    chosen = _attribute_compatibility(goal, selected)
    alternates = [_attribute_compatibility(goal, text) for text in captions.values() if text != selected]
    if not alternates or chosen is False or True in alternates:
        return None
    if chosen is True or (len(alternates) == 1 and alternates[0] is False):
        return ids[0]
    return None


def supported_attributes(goal: str, captions: dict[int, str]) -> list[str]:
    """Expose only captions with a non-contradictory and unique visible match."""
    return sorted(text for text in captions.values() if confirm_attribute(goal, text, captions) is not None)


def captions_above(frame: Frame, context: str, choices: list[int]) -> dict[int, str]:
    """Match independent text to equally placed controls on one visible row.

    Use it as labeled screen evidence only. It carries neither an action
    verb nor authority to expand the executor's original AX candidate set.
    """
    if not 2 <= len(choices) <= 6:
        return {}
    dimensions = _SCREEN.search(context)
    if not dimensions or tuple(map(int, dimensions.groups())) != (frame.width, frame.height):
        return {}
    table = _table(context)
    if table is None:
        return {}
    row = sorted((item for item in table if item.id in choices), key=lambda item: item.x)
    if len(row) != len(choices) or any(item.disabled for item in row):
        return {}
    span_y = max(item.y for item in row) - min(item.y for item in row)
    if span_y > max(8, frame.height // 30) or len({item.layer for item in row}) != 1:
        return {}
    if any(right.x - left.x < 45 for left, right in zip(row, row[1:])):
        return {}
    evidence = [line for line in read_frame(frame) if line.confidence >= _MIN_CONFIDENCE]
    captions = {}
    used = set()
    names = {item.label.casefold() for item in row}
    for item in row:
        nearby = [
            (item.y - line.box[3], line)
            for line in evidence
            if line.box[0] <= item.x <= line.box[2]
            and 12 <= item.y - line.box[3] <= min(frame.height // 4, 220)
            and line.text.casefold() not in names
            and sum(line.box[0] <= other.x <= line.box[2] for other in row) == 1
        ]
        nearby.sort(key=lambda pair: pair[0])
        if not nearby or (len(nearby) > 1 and nearby[1][0] - nearby[0][0] < 12):
            return {}
        caption = nearby[0][1]
        if caption.text.casefold() in used:
            return {}
        used.add(caption.text.casefold())
        captions[item.id] = caption.text
    return captions
