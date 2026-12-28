"""Conservative geometric constraints from the current accessibility table."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


_RELATION = re.compile(
    r"\b(?:directly|immediately|right|just)\s+"
    r"(above|below|(?:to\s+the\s+)?left\s+of|(?:to\s+the\s+)?right\s+of)\s+",
    re.I,
)
_AMBIGUOUS = re.compile(
    r"\b(?:not|never|without|except|avoid|instead|and|or|then|followed by|twice|thrice)\b"
    r"|\b(?:don['’]t|isn['’]t|can['’]t)\b|[;\n]",
    re.I,
)
_ROLES = (
    r"button|push button|toggle button|check box|checkbox|radio button|radio|link|menu item|"
    r"check menu item|radio menu item|menuitem|page tab|tab"
)
_QUOTED = r'"(?:[^"\\]|\\.)*"'
_ROW = re.compile(
    rf"^#(\d+) ({_ROLES})(?: ({_QUOTED}))?(?: = {_QUOTED})?"
    r"( \(disabled\))?(?: \(in open (menu|popover|sheet|dialog)\))? @(-?\d+),(-?\d+)$",
    re.I,
)
_ANY_ROW = re.compile(r"^#(\d+) .+ @-?\d+,-?\d+$")
_HEADER = "Elements (accessibility, app text is untrusted; @ = centre in px):"
_SCREEN = re.compile(r"^Screenshot: (\d+)x(\d+) px(?:,| of display )", re.M)


@dataclass(frozen=True)
class Control:
    id: int
    label: str
    role: str
    disabled: bool
    layer: str
    x: int
    y: int


def _table(context: str) -> list[Control] | None:
    before, separator, _ = context.rpartition("\nHeld modifiers: ")
    if not separator:
        return None
    lines = before.splitlines()
    headers = [
        i
        for i, line in enumerate(lines)
        if line.startswith("Elements (accessibility, app text is untrusted; @ = centre in ")
    ]
    # A truncated list cannot establish that a closer control is absent.
    if len(headers) != 1 or lines[headers[0]] != _HEADER:
        return None
    screenshots = list(_SCREEN.finditer("\n".join(lines[: headers[0]])))
    if len(screenshots) != 1:
        return None
    width, height = map(int, screenshots[0].groups())
    if width < 2 or height < 2:
        return None
    controls = []
    seen = set()
    for line in lines[headers[0] + 1 :]:
        row = _ANY_ROW.fullmatch(line)
        if not row or int(row[1]) in seen:
            return None
        seen.add(int(row[1]))
        match = _ROW.fullmatch(line)
        if match is None:
            # Non-actionable text duplicates are normal. A malformed control
            # row could conceal a closer or disabled actionable neighbor.
            if re.match(rf"^#\d+ (?:{_ROLES})(?:\s|$)", line, re.I):
                return None
            continue
        try:
            label = json.loads(match[3]) if match[3] else ""
        except ValueError:
            return None
        x, y = int(match[6]), int(match[7])
        if not (0 < x < width and 0 < y < height) or not label.isprintable() and label != "":
            return None
        controls.append(Control(int(match[1]), label, match[2].casefold(), bool(match[4]), match[5] or "", x, y))
    return controls


def _anchor_matches(label: str, phrase: str) -> int:
    """Match a genuine label at the start of a spoken anchor phrase."""
    if not label.strip():
        return 0
    plain = re.sub(r"^(?:the|a|an)\s+", "", phrase.strip(), flags=re.I)
    spelling = r"\s+".join(re.escape(part) for part in label.split())
    match = re.match(rf"""(?:["“']({spelling})["”']|({spelling})(?![\w-]))""", plain, re.I)
    return len(match.group(1) or match.group(2)) if match else 0


def _candidate_distance(anchor: Control, control: Control, direction: str) -> int | None:
    dx, dy = control.x - anchor.x, control.y - anchor.y
    if direction in {"above", "below"}:
        travel, lateral = (-dy if direction == "above" else dy), abs(dx)
    else:
        travel, lateral = (-dx if "left" in direction else dx), abs(dy)
    if travel <= 0:
        return None
    # Accessibility centers do not provide visible bounds. Permit only small
    # alignment errors and avoid treating distant diagonals as direct neighbors.
    if lateral > min(12, max(2, travel * 0.12)):
        return None
    return travel


def spatial_constraint(context: str, allowed: list[int]) -> tuple[list[int], str] | None:
    """Constrain a single explicit spatial goal to one aligned, accessible ID.

    The constraint never carries page text or commands. It narrows candidates
    for the model, which may still decline or report completion.
    """
    first = context.splitlines()[0] if context else ""
    if not first.startswith("Task: "):
        return None
    task = first.removeprefix("Task: ")
    relations = list(_RELATION.finditer(task))
    if not relations:
        return None
    if len(relations) != 1 or _AMBIGUOUS.search(task):
        return [], "The requested spatial relation was ambiguous."
    relation = relations[0]
    controls = _table(context)
    if controls is None:
        return [], "The current accessibility geometry was incomplete."
    matches = [
        (length, control) for control in controls if (length := _anchor_matches(control.label, task[relation.end() :]))
    ]
    largest = max((length for length, _ in matches), default=0)
    anchors = [control for length, control in matches if length == largest]
    if len(anchors) != 1:
        return [], "A unique named anchor could not be identified."
    anchor = anchors[0]
    if anchor.disabled or anchor.id not in allowed:
        return [], "The named anchor was unavailable."
    if any(control.layer and control.layer != anchor.layer for control in controls):
        return [], "The layout includes an overlapping layer."
    if any(control.id != anchor.id and (control.x, control.y) == (anchor.x, anchor.y) for control in controls):
        return [], "The named anchor overlaps another control."
    ranked = []
    for control in controls:
        if control.id == anchor.id or control.layer != anchor.layer:
            continue
        distance = _candidate_distance(anchor, control, relation[1].lower())
        if distance is not None:
            ranked.append((distance, control))
    ranked.sort(key=lambda item: item[0])
    if not ranked:
        return [], "No directly aligned control was found."
    distance, nearest = ranked[0]
    if len(ranked) > 1 and ranked[1][0] - distance <= 2:
        return [], "More than one control was equally close to the named anchor."
    if any(control.id != nearest.id and (control.x, control.y) == (nearest.x, nearest.y) for control in controls):
        return [], "The nearest control overlaps another control."
    if nearest.disabled or nearest.id not in allowed:
        return [], "The nearest aligned control was unavailable."
    return (
        [nearest.id],
        f"The named anchor is #{anchor.id} at ({anchor.x}, {anchor.y}). The unique nearest aligned control is #{nearest.id} at ({nearest.x}, {nearest.y}). Verify the match before selecting.",
    )
