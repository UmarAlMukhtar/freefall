"""Scoped, in-memory references from a successful screen outline."""

import hashlib
import json
import math
import re
import time

import point
from gestures import Target, WINDOW_ADDRESS, _window_snapshot
from session_tasks import private_request


MAX_AGE = 15.0
OUTLINE_MAX_AGE = 2.0
FAILURE = "I couldn't verify that target. Point to it again."
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REFERENCE_LEADIN = re.compile(
    r"^(?:(?:ok(?:ay)?|alright|all right|now|please|(?:can|could|would|will) you)[\s,]+){1,5}", re.I
)
_REFERENCE_CLICK = re.compile(
    r"(?:click|tap) (?:on )?(?:it|that|that one|the (?:one|button) you (?:just )?(?:highlighted|pointed to))"
    r"(?:,? please)?",
    re.I,
)
_COMPOUND_LABEL = re.compile(r"\b(?:and|then|or)\s+(?:click|tap|press|open|choose|select|scroll|drag)\b", re.I)
_ACTIONS = frozenset({"activate", "click", "jump", "press", "select", "toggle"})


def matches(text):
    if not isinstance(text, str) or len(text) > 160 or private_request(text):
        return False
    command = point.normalize(text.strip().rstrip(" .!?"))
    command = _REFERENCE_LEADIN.sub("", command, count=1)
    return _REFERENCE_CLICK.fullmatch(command) is not None


def _fresh(observed_at, max_age):
    if type(observed_at) not in (int, float) or not 0 <= observed_at < 1e12 or not math.isfinite(observed_at):
        return False
    return 0 <= time.monotonic() - observed_at <= max_age


def _labels(label):
    if isinstance(label, str) and 0 < len(label) <= 100 and not _COMPOUND_LABEL.search(label):
        labels = point.safe_labels("highlight " + label)
        if (
            labels
            and labels[0] == label
            and all(item and not point.CLICK_BLOCKED.search(item) for item in labels)
            and not private_request(label)
        ):
            return labels
    return None


def _rect(rect):
    if (
        not isinstance(rect, (list, tuple))
        or len(rect) != 4
        or any(type(value) is not int or abs(value) > 2**31 - 1 for value in rect)
        or min(rect[2:]) <= 0
    ):
        raise ValueError(FAILURE)
    return tuple(rect)


def _view(anchor):
    pid, window = anchor["pid"], anchor["window"]
    outer, rect = _rect(anchor["outer"]), _rect(anchor["rect"])
    monitor, workspace, title_hash = anchor["monitor"], anchor["workspace"], anchor["title_hash"]
    if (
        type(pid) is not int
        or not 2 <= pid < 2**31
        or not isinstance(window, str)
        or WINDOW_ADDRESS.fullmatch(window) is None
        or type(monitor) is not int
        or not 0 <= monitor < 2**31
        or type(workspace) is not int
        or not 1 <= workspace < 2**31
        or not isinstance(title_hash, str)
        or _DIGEST.fullmatch(title_hash) is None
        or not point.contains(outer, rect)
    ):
        raise ValueError(FAILURE)
    return pid, window.casefold(), outer, rect, monitor, workspace, title_hash


def _fingerprint(label, anchor):
    payload = json.dumps((label, _view(anchor)), separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def remember(text, instruction):
    """Bind the requested label to the view that successfully showed its outline."""
    labels = point.safe_labels(text)
    if (
        not labels
        or private_request(text)
        or not _labels(labels[0])
        or type(instruction) is not dict
        or instruction.get("op") != "outline"
    ):
        return None
    anchor = instruction.get("anchor")
    if type(anchor) is not dict or not _fresh(anchor.get("observed_at"), OUTLINE_MAX_AGE):
        return None
    try:
        return {
            "label": labels[0],
            "fingerprint": _fingerprint(labels[0], anchor),
            "observed_at": anchor["observed_at"],
        }
    except (ValueError, KeyError, TypeError):
        return None


def valid(ref):
    return (
        type(ref) is dict
        and ref.keys() == {"label", "fingerprint", "observed_at"}
        and _fresh(ref["observed_at"], MAX_AGE)
        and isinstance(ref["fingerprint"], str)
        and _DIGEST.fullmatch(ref["fingerprint"]) is not None
        and _labels(ref["label"]) is not None
    )


def _actionable(api, match, label):
    window, node, pid = match
    if (
        point.secure_attributes(window)
        or point.secure_attributes(node)
        or not point.has_states(node, api, (*point.VISIBLE_STATES, "STATE_SENSITIVE", "STATE_ENABLED"))
        or node.get_process_id() != pid
        or point.normalize(node.name) not in label
    ):
        return False
    action = node.queryAction()
    return 0 < action.nActions <= 16 and any(
        point.normalize(action.getName(index)) in _ACTIONS for index in range(action.nActions)
    )


def resolve(ref, target: Target):
    """Re-identify the same actionable control in the same foreground window."""
    try:
        import pyatspi

        if not valid(ref) or not isinstance(target, Target):
            raise ValueError(FAILURE)
        label = ref["label"]
        labels = _labels(label)
        before = _window_snapshot(point.active_compositor_window(timeout=0.15))
        expected = (
            target.pid,
            target.address,
            target.app,
            target.title,
            target.workspace,
            target.rect,
            target.monitor_id,
        )
        if before != expected:
            raise ValueError(FAILURE)
        found = point.find_control(pyatspi, labels, missing=[])
        if found is None or found[2] != target.pid or not _actionable(pyatspi, found, labels):
            raise ValueError(FAILURE)
        rect = point.target_rect(pyatspi, found, wayland=True)
        # Revalidate the same AX node after calculating its current rectangle.
        if point.find_control(pyatspi, labels, missing=[]) != found or not _actionable(pyatspi, found, labels):
            raise ValueError(FAILURE)
        if point.target_rect(pyatspi, found, wayland=True) != rect:
            raise ValueError(FAILURE)
        after = point.active_compositor_window(timeout=0.15)
        if _window_snapshot(after) != before or not valid(ref):
            raise ValueError(FAILURE)
        anchor = {
            "pid": target.pid,
            "window": target.address,
            "outer": target.rect,
            "workspace": target.workspace,
            "rect": rect,
            **point.anchor_view(after),
        }
        if _fingerprint(label, anchor) != ref["fingerprint"]:
            raise ValueError(FAILURE)
        return rect[0] + rect[2] // 2, rect[1] + rect[3] // 2
    except Exception:
        raise ValueError(FAILURE) from None
