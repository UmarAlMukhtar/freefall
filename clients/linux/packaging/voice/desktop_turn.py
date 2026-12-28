"""Locate screen annotations and broker reviewed gestures on the active application.

The native client owns the approved portal stream and physical stop shortcut.
A model may propose a position. Only the attended review can authorize it.
No request, screen data or approval is stored on disk.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import math
import os
import re
import time
import unicodedata

import gestures
import point
import preferences
import visual_target

# Hyprland keeps drawing the companion and approval marker during their
# close animation, even after GTK sync and removal from the layer list.
# A tiled browser can still show the larger review card after the smaller
# companion has faded. Wait before the first comparison so that even one
# observed change to the reviewed target is enough to stop dispatch.
OVERLAY_FADE_SECONDS = 0.270
REVIEW_FADE_SECONDS = 0.470


def _unobstructed_frame(view, cancelled, *, after_review=False):
    delay = REVIEW_FADE_SECONDS if after_review else OVERLAY_FADE_SECONDS
    deadline = time.monotonic() + delay
    # A short polling period lets the physical stop/lock interrupt the
    # compositor delay. Never use a frame from before the UI was hidden.
    for _ in range(math.ceil(delay / 0.03)):
        if view.cancelled():
            raise InterruptedError("Gesture cancelled. I didn't send any input.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.03, remaining))
    if cancelled():
        raise InterruptedError("Gesture cancelled. I didn't send any input.")
    return view.frame()


@dataclass(frozen=True)
class Intent:
    kind: str
    subject: str
    destination: str = ""
    detents: int = 0


_MOVE = re.compile(r"(?:move (?:my |the )?(?:mouse|pointer|cursor) (?:over |to )|hover (?:over |on ))(.+)", re.I)
_DRAG = re.compile(r"drag (?:from )?(.+?) (?:onto|to) (.+)", re.I)
_CLICK = re.compile(r"(?:click|tap)(?: on)? (.+)", re.I)
_CHOOSE = re.compile(r"(?:choose|select) (.+)", re.I)
_PRESS_CONTROL = re.compile(r"press (.+\s+(?:button|control|tab|link|menu item|switch))", re.I)
_NON_TARGET = re.compile(
    r"(?:all(?:\s+.*)?|everything|none|nothing|it|that|this|them)|"
    r"(?:the )?(?:(?:ctrl|control|shift|alt|option|super|meta|windows|win|command|cmd|fn|esc|escape"
    r"|page up|page down|caps lock|num lock|delete|backspace|enter|return|spacebar|f\d{1,2})[+\s-]+)+"
    r"(?:button|control|tab|link|menu item|switch)",
    re.I,
)
_KEY_TARGET = re.compile(
    r"(?:the )?(?:(?:ctrl|control|shift|alt|option|super|meta|windows|win|command|cmd|fn)"
    r"(?:\s*[+,-]\s*|\s+))+(?:[a-z\d]|enter|tab|left|right|up|down|home|end)"
    r"(?:\s+(?:button|control|tab|link|menu item|switch))?",
    re.I,
)
_HOLD = re.compile(r"(?:(?:click|press|tap) and hold|long[ -]press)(?: on)? (.+)", re.I)
_HOLD_MODIFIER = re.compile(
    r"\b(?:for|until|seconds?|milliseconds?|release|hold|indefinitely|keep|while|keys?|button down|"
    r"ctrl|control|alt|super|shift|enter|spacebar|escape|tab|f\d{1,2})\b",
    re.I,
)
_SCROLL = re.compile(
    r"scroll(?: (?:this |the )?(?:page|window|view))? (up|down)"
    r"(?: (a bit|a little|slightly|[1-5](?: (?:lines?|steps?|notches))?))?(?: (?:over|inside) (.+))?",
    re.I,
)
_COMPOUND = re.compile(
    r"[,;:\n]|[!?\.]\s|\b(?:and|then|after|instead|before|or|unless|but|except|without|not|never|"
    r"dont|don't|should|would|could|repeat|twice|double|right click|type|write|edit|execute|"
    r"paste|run|press|enter|save|post|publish|launch|upload|download|share|close|archive|"
    r"unsubscribe|erase|cancel|password|pin|agree|authorize|join|record|microphone|camera)\b",
    re.I,
)
_SCOPED = re.compile(r"\b(?:in|using|via|on)\s+(?!screen\b|this (?:page|screen)\b)", re.I)
_BROWSER_SCOPE = r"(?:in (?:the |my |this |current )?(?:web )?browser)"
_BROWSER_CLOSE = re.compile(
    rf"(?:{_BROWSER_SCOPE},? )?close (all (?:the |my )?(?:browser )?tabs|(?:this|the current|the active) (?:browser )?tab)"
    rf"(?: {_BROWSER_SCOPE}| in (?:this|the current) (?:browser )?window)?(?:,? please)?",
    re.I,
)


def browser_close_shortcut(text: str) -> str | None:
    """Recognize only requests to close tabs in the foreground browser."""
    if len(text) <= 160 and text.isprintable():
        request = " ".join(text.split()).rstrip(" .!?")
        if match := _BROWSER_CLOSE.fullmatch(request):
            return gestures.BROWSER_CLOSE_WINDOW if match[1].lower().startswith("all ") else gestures.BROWSER_CLOSE_TAB
    return None


_COUNTDOWN_KEYS = frozenset(
    (
        "ctrl+f",
        "ctrl+l",
        "ctrl+plus",
        "ctrl+minus",
        "ctrl+0",
        "f11",
        "pageup",
        "pagedown",
        "left",
        "right",
        "up",
        "down",
        "home",
        "end",
        "tab",
        "shift+tab",
    )
)


def _countdown_enabled() -> bool:
    options = preferences.load()
    return options.get("reviewed_gestures") is True and options.get("action_countdown") is True


def _countdown_review(gesture) -> dict:
    # An OCR label is insufficient to identify a noncommitting click. Keep
    # all pixel-located clicks, drags and holds on explicit approval.
    eligible = gesture.kind in {"move", "scroll"} or (
        gesture.kind == "key"
        and gesture.shortcut in _COUNTDOWN_KEYS | {gestures.BROWSER_CLOSE_TAB, gestures.BROWSER_CLOSE_WINDOW}
    )
    return {"countdown_allowed": _countdown_enabled} if eligible and _countdown_enabled() else {}


def _review_permitted(countdown, approved_monotonic, approved_boot):
    now = time.monotonic()
    return 0 <= now - approved_monotonic < 3 and (
        not countdown
        or (
            _countdown_enabled()
            and abs((time.clock_gettime(time.CLOCK_BOOTTIME) - approved_boot) - (now - approved_monotonic)) <= 0.25
        )
    )


def _run_browser_close(shortcut, report):
    from freefall_voice import SessionLockCheck
    from gesture_review import review

    lock = SessionLockCheck()
    if lock(immediate=True):
        raise InterruptedError("The desktop is locked.")
    try:
        target = gestures.capture_target(locked=lock)
    except ValueError:
        target = None
    if target is None or not gestures.is_browser(target):
        raise InterruptedError("Focus the browser window with the tabs you want to close, then ask again.")
    closes_window = shortcut == gestures.BROWSER_CLOSE_WINDOW
    description = "Close all tabs in this window" if closes_window else "Close active tab in this window"
    gesture = gestures.Gesture("key", _logical(target, (0.5, 0.5)), shortcut=shortcut)
    countdown = _countdown_review(gesture)

    def cancelled():
        return lock(immediate=True) or preferences.load().get("reviewed_gestures") is not True

    def verify():
        if not closes_window:
            return None
        deadline = time.monotonic() + 0.8
        while time.monotonic() < deadline and not cancelled():
            if gestures.browser_window_closed(target, locked=lock):
                return "Closed all tabs in the reviewed browser window."
            time.sleep(0.05)
        return None

    # This sends at most one input event pair. Cancellation remains available
    # through the review and the parent task supervisor.
    with _phase(report, "input"):
        detail = "Runs after the countdown unless you cancel" if countdown else "Approve or cancel in the review card"
        report("status", description + "?", detail)
        if not review(target, gesture, description=description, cancelled=cancelled, timeout=15.0, **countdown):
            raise InterruptedError("Tab closing was cancelled.")
        approved_monotonic = time.monotonic()
        approved_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
        ready = _same_target(target, lock, check_cursor=False)
        outcome = gestures.execute(
            ready,
            gesture,
            authorized=lambda: not cancelled() and _review_permitted(countdown, approved_monotonic, approved_boot),
            cancelled=cancelled,
            locked=lock,
            verify=verify,
        )
    if not outcome.dispatched:
        report("error", "The browser close request wasn't sent.", interrupted=True)
    elif outcome.verified:
        report("done", outcome.evidence)
    elif closes_window:
        report("done", "Sent the close request. Check the browser for a confirmation prompt.")
    else:
        report("done", "Sent Close Tab to the reviewed browser.")


def parse(text: str) -> Intent | None:
    """Keep quoted, conditional, multi-action and explicitly app-scoped tasks on existing routes."""
    if not isinstance(text, str) or not 1 <= len(text) <= 210 or not text.isprintable():
        return None
    text = " ".join(unicodedata.normalize("NFKC", text).split()).rstrip(" .!?")
    if shortcut := gestures.navigation_key(text):
        return Intent("key", shortcut)
    hold = _HOLD.fullmatch(text)
    press = _PRESS_CONTROL.fullmatch(text)
    subject = hold[1] if hold else press[1] if press else text
    if _COMPOUND.search(subject) or visual_target.UNSAFE.search(subject) or point.CLICK_BLOCKED.search(subject):
        return None
    if hold:
        # Never silently substitute the fixed press for a requested duration.
        if _HOLD_MODIFIER.search(subject):
            return None
        intent = Intent("hold", subject)
    elif m := _SCROLL.fullmatch(text):
        amount = m[2] or ""
        intensity = (int(amount[0]) if amount[:1].isdigit() else 1) if amount else 3
        label = m[3] or ""
        intent = Intent("scroll", label, detents=intensity if m[1].lower() == "down" else -intensity)
    elif m := _DRAG.fullmatch(text):
        intent = Intent("drag", m[1], m[2])
    elif m := _MOVE.fullmatch(text):
        intent = Intent("move", m[1])
    elif m := (_CLICK.fullmatch(text) or _CHOOSE.fullmatch(text) or press):
        label = m[1]
        if _label(label) is None or _NON_TARGET.fullmatch(label) or _KEY_TARGET.fullmatch(label):
            return None
        intent = Intent("click", label)
    else:
        return None
    for label in (intent.subject, intent.destination):
        if len(label) > visual_target.MAX_LABEL or _SCOPED.search(label):
            return None
    return intent


def _visual_click_window(intent: Intent):
    """Allow visual review only after a complete AX scan found no matching control."""
    request = "highlight " + intent.subject
    if any(s in point.CALCULATOR_KEYS for s in point.parse(request) or ()):
        return None
    try:
        point.locate(request, strict_fallback=True)
    except point.NoAccessibleMatch as missing:
        return missing.window
    return None


def _label(subject):
    if not isinstance(subject, str) or len(subject) > visual_target.MAX_LABEL or not subject.isprintable():
        return None
    subject = " ".join(unicodedata.normalize("NFKC", subject).split())
    if _COMPOUND.search(subject) or _SCOPED.search(subject):
        return None
    if point.CLICK_BLOCKED.search(subject) or point.SECURE_VALUE.search(subject):
        return None
    return visual_target._safe_label(subject)


@contextmanager
def _phase(report, phase):
    # The production action pipe waits for a unique, matching supervisor ticket.
    report(phase + "_begin", "")
    try:
        yield
    finally:
        report(phase + "_end", "")


def _logical(target, fraction):
    if len(fraction) != 2 or not all(type(v) in (float, int) and 0.015 <= v <= 0.985 for v in fraction):
        raise ValueError("The proposed position is outside the visible application.")
    x, y, w, h = target.rect
    return x + int(fraction[0] * w), y + int(fraction[1] * h)


def _locate(target, intent, frame):
    """Return points in both crop fractions and compositor logical units."""
    if intent.kind == "key":
        # The call is bound to the approved window address. Check multiple
        # parts of the app before dispatch, without moving the pointer.
        anchor = (0.5, 0.5)
        gesture = gestures.Gesture("key", _logical(target, anchor), shortcut=intent.subject)
        gestures._check_shape(target, gesture)
        return gesture, [(0.25, 0.25), (0.75, 0.75), anchor]
    points = []
    for label in [intent.subject, intent.destination] if intent.destination else [intent.subject]:
        if label:
            found = visual_target.find(frame, label)
            if found is None:
                raise ValueError("I couldn't identify a unique, safe target in the visible app.")
            points.append((found.x, found.y))
        else:
            # Explicit unqualified scroll targets the current content area.
            points.append((0.5, 0.55))
    start = _logical(target, points[0])
    end = _logical(target, points[1]) if len(points) == 2 else None
    return gestures.Gesture(intent.kind, start, end, intent.detents), points


def _grounded_click(target, reference):
    from grounded import resolve

    x, y = resolve(reference, target)
    left, top, width, height = target.rect
    fractions = ((x - left) / width, (y - top) / height)
    if not all(0.015 <= value <= 0.985 for value in fractions):
        raise ValueError("The referenced control is outside the visible application.")
    gesture = gestures.Gesture("click", (x, y))
    gestures._check_shape(target, gesture)
    return gesture, [fractions]


def _same_target(expected, locked, *, check_cursor=True):
    now = gestures.capture_target(locked=locked)
    if not expected.same_view(now):
        raise InterruptedError("The app, tab or workspace changed.")
    if check_cursor and math.dist(expected.cursor, now.cursor) > gestures.CURSOR_TOLERANCE:
        raise InterruptedError("You moved the pointer.")
    return now


def _observation(before, after, position, kind):
    """Only report pixel evidence. A repaint cannot certify a semantic goal."""
    if kind not in ("key", "scroll") and visual_target.same_patch(before, after, position):
        return None
    from PIL import ImageChops, ImageStat

    with visual_target._decode(before) as a, visual_target._decode(after) as b:
        if a.size != b.size:
            return None
        w, h = a.size
        x, y = int(position[0] * w), int(position[1] * h)
        region = (max(0, x - 120), max(0, y - 80), min(w, x + 120), min(h, y + 80))
        if kind == "scroll":
            region = (w // 4, h // 4, 3 * w // 4, 3 * h // 4)
        elif kind == "key":
            # A focus border or Find bar may appear far from the center.
            # Require a substantial local change and never infer task success.
            delta = ImageChops.difference(a, b)
            if any(
                max(ImageStat.Stat(delta.crop((x, y, min(w, x + 96), min(h, y + 64)))).mean) >= 10
                for y in range(0, max(1, h - 32), 64)
                for x in range(0, max(1, w - 48), 96)
            ):
                return "The visible area changed."
            return None
        delta = ImageChops.difference(a.crop(region), b.crop(region))
        if max(ImageStat.Stat(delta).mean) >= 4:
            return "The visible area changed."
    return None


def _run(intent, report, accessible_window=None, *, point_ref=None):
    from freefall_voice import SessionLockCheck, voice_screen_requested
    from gesture_review import review
    from native_view import View

    valid_grounding = None
    if point_ref is not None:
        from grounded import valid as valid_grounding

    def grounding_permitted():
        return valid_grounding is None or (valid_grounding(point_ref) and voice_screen_requested())

    lock = SessionLockCheck()
    if lock(immediate=True):
        raise InterruptedError("The desktop is locked.")
    target = gestures.capture_target(locked=lock)
    if accessible_window is not None and gestures._window_snapshot(accessible_window) != (
        target.pid,
        target.address,
        target.app,
        target.title,
        target.workspace,
        target.rect,
        target.monitor_id,
    ):
        raise InterruptedError("The foreground changed before I could check the target.")
    report("status", "Checking the active window", "Using your approved display and stop shortcut")
    # Claim the turn before opening the stream. A new wake at any point
    # during proposal or review must withdraw this gesture, too.
    with _phase(report, "input"), View(target, report) as view:

        def cancelled():
            return view.cancelled() or lock() or not grounding_permitted()

        # The portal picker and initial shortcut confirmation may take focus.
        # Recheck the original window, then take a new cursor baseline.
        target = _same_target(target, lock, check_cursor=False)
        with _phase(report, "capture"):
            frame = _unobstructed_frame(view, cancelled)
        report(
            "status",
            "Checking the shortcut" if intent.kind == "key" else "Locating the target",
            "Only the active window is checked locally",
        )
        if point_ref is None:
            gesture, fractions = _locate(target, intent, frame)
        else:
            gesture, fractions = _grounded_click(target, point_ref)
        _same_target(target, lock)
        if cancelled():
            raise InterruptedError("Pointer control stopped.")
        description = intent.subject or ("Scroll down" if intent.detents > 0 else "Scroll up")
        if intent.destination:
            description += " → " + intent.destination
        if intent.kind == "key":
            description = "Send once to the focused window"
        countdown = _countdown_review(gesture) if point_ref is None else {}
        report(
            "status",
            "Review the shortcut" if intent.kind == "key" else "Review the marked gesture",
            "Runs after the countdown unless you cancel" if countdown else "Approve or cancel in the review card",
        )
        if not review(target, gesture, description=description, cancelled=cancelled, timeout=15.0, **countdown):
            raise InterruptedError("Gesture cancelled. I didn't send any input.")
        approved_at = time.monotonic()
        approved_boot = time.clock_gettime(time.CLOCK_BOOTTIME)
        # Clicking the approval button moves the cursor. All other identities
        # must still match. A fresh frame must independently match the proposal.
        approved = _same_target(target, lock, check_cursor=False)
        with _phase(report, "capture"):
            current = _unobstructed_frame(view, cancelled, after_review=True)
            if not all(visual_target.same_patch(frame, current, p) for p in fractions):
                raise InterruptedError("The proposed target changed. I didn't send any input.")
            ready = _same_target(approved, lock)
            if point_ref is not None:
                checked, _ = _grounded_click(ready, point_ref)
                if checked.at != gesture.at:
                    raise InterruptedError("The highlighted control moved. Point to it again.")
                ready = _same_target(ready, lock)

            def permitted():
                return (
                    not view.cancelled()
                    and 0 <= time.monotonic() - approved_at < 8
                    and preferences.load().get("reviewed_gestures") is True
                    and grounding_permitted()
                    and (not countdown or _review_permitted(countdown, approved_at, approved_boot))
                )

            # F11 changes the approved crop itself. Only the same browser
            # window's compositor state can attest this transition.
            fullscreen = None
            if gesture.kind == "key" and gesture.shortcut == "f11":
                fullscreen = gestures.fullscreen_state(ready, locked=lock)
                if fullscreen is None:
                    raise InterruptedError("I couldn't verify fullscreen in the current browser. I didn't send F11.")

            def post_action_frame():
                try:
                    return view.frame()
                except gestures.FreshFrameUnavailable:
                    if not voice_screen_requested():
                        raise gestures.GestureInterrupted("Voice screen sharing was disabled.") from None
                    raise

            def verify():
                if fullscreen is not None:
                    deadline = time.monotonic() + 0.85
                    while time.monotonic() < deadline and permitted() and not lock(immediate=True):
                        state = gestures.fullscreen_state(ready, locked=lock, allow_geometry_change=True)
                        if state is None:
                            return None
                        if state != fullscreen:
                            return "The browser entered fullscreen." if state else "The browser left fullscreen."
                        time.sleep(0.04)
                    return None
                fresh = post_action_frame()
                if gesture.kind == "move":
                    actual = gestures.capture_target(locked=lock)
                    if ready.same_view(actual) and math.dist(actual.cursor, gesture.at) <= gestures.CURSOR_TOLERANCE:
                        return "The cursor reached the marked point."
                    return None
                evidence = _observation(current, fresh, fractions[-1], gesture.kind)
                if evidence is not None:
                    return evidence
                # The compositor can deliver a frame between button release
                # and the app's repaint. Observe once more, never send again.
                if not permitted() or lock(immediate=True):
                    return None
                observed = gestures.capture_target(locked=lock)
                if not ready.same_view(observed):
                    return None
                time.sleep(0.055)
                if not permitted() or lock(immediate=True):
                    return None
                _same_target(observed, lock)
                return _observation(current, post_action_frame(), fractions[-1], gesture.kind)

            with _phase(report, "input"):
                if not permitted() or lock(immediate=True) or time.monotonic() - approved_at >= 3:
                    raise InterruptedError("The approval expired. I stopped before sending input.")
                return gestures.execute(
                    ready,
                    gesture,
                    authorized=permitted,
                    cancelled=view.cancelled,
                    locked=lock,
                    verify=verify,
                )


def _annotation_geometry(target, candidate, label):
    """Return a bounded subject box and fresh-frame verification positions."""
    position = (candidate.x, candidate.y)
    x, y = _logical(target, position)
    ox, oy, width, height = target.rect
    points = [position]
    box = candidate.box
    if visual_target._bounded_box(box, position):
        lx, ty, rx, by = box
        left, right = ox + math.floor(lx * width) - 8, ox + math.ceil(rx * width) + 8
        top, bottom = oy + math.floor(ty * height) - 8, oy + math.ceil(by * height) + 8
        # A long OCR label can extend outside the center verification patch.
        points.extend((lx + (rx - lx) * ratio, candidate.y) for ratio in (0.18, 0.82))
    else:
        # The vision model attests a point only. Reserve extra space around
        # it so a speech bubble doesn't sit over the item it describes.
        half_width = max(30, min(110, 4 * len(label)))
        left, right, top, bottom = x - half_width, x + half_width, y - 20, y + 20
    left, right = max(ox, left), min(ox + width, right)
    top, bottom = max(oy, top), min(oy + height, bottom)
    return [left, top, right - left, bottom - top], points


def annotation_anchor(subject, report):
    """Locate a named subject in the approved foreground app without sending input."""
    label = _label(subject)
    if (
        label is None
        or _NON_TARGET.fullmatch(label)
        or os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local"
        or not os.environ.get("FREEFALL_VOICE_STOP_ID")
        or preferences.load().get("reviewed_gestures") is not True
    ):
        return None
    from freefall_voice import SessionLockCheck, voice_screen_requested
    from native_view import View

    if not voice_screen_requested():
        return None
    lock = SessionLockCheck()
    try:
        if lock(immediate=True):
            return None
        target = gestures.capture_target(locked=lock)
        report("status", "Locating the annotation target", "Only the active window is checked locally")
        # Reserve a supervisor ticket so a correction, stop or lock cancels
        # capture. This procedure never opens a pointer transport.
        with _phase(report, "input"), View(target, report) as view:

            def cancelled():
                return view.cancelled() or lock()

            target = _same_target(target, lock, check_cursor=False)
            with _phase(report, "capture"):
                before = _unobstructed_frame(view, cancelled)
                candidate = visual_target.find(before, label)
                if candidate is None or cancelled():
                    return None
                _same_target(target, lock, check_cursor=False)
                after = view.frame()
                rect, points = _annotation_geometry(target, candidate, label)
                if not all(visual_target.same_patch(before, after, position) for position in points) or cancelled():
                    return None
                target = _same_target(target, lock, check_cursor=False)
                if (
                    lock(immediate=True)
                    or not voice_screen_requested()
                    or preferences.load().get("reviewed_gestures") is not True
                ):
                    return None
                return {
                    "rect": rect,
                    "outer": list(target.rect),
                    "pid": target.pid,
                    "window": target.address,
                    "workspace": target.workspace,
                    "observed_at": target.observed_at,
                }
    except (OSError, ValueError, ImportError):
        # Raw capture errors can contain sensitive desktop information.
        # Supervisor ticket failures still go to the action dispatcher.
        return None


def try_grounded(text, point_ref, report) -> bool:
    """A reference click is terminal, even when the previous outline expired."""
    import grounded
    from freefall_voice import voice_screen_requested

    if not grounded.matches(text):
        return False
    if not grounded.valid(point_ref):
        report("error", "Point to the control again before asking me to click it.")
        return True
    if (
        os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local"
        or not os.environ.get("FREEFALL_VOICE_STOP_ID")
        or preferences.load().get("reviewed_gestures") is not True
        or not gestures.available()
        or not voice_screen_requested()
    ):
        report("error", "This click needs reviewed gestures, screen access and an active stop shortcut.")
        return True
    try:
        outcome = _run(Intent("click", "Click the highlighted control"), report, point_ref=point_ref)
    except InterruptedError as exc:
        report("error", str(exc) or "The click was cancelled.", interrupted=True)
    except (OSError, ValueError, RuntimeError, ImportError):
        report("error", "I couldn't verify the highlighted control. Point to it again.", interrupted=True)
    else:
        if outcome.dispatched and outcome.verified:
            report("done", "Clicked once. " + outcome.evidence, screen_context=True)
        elif outcome.dispatched:
            report("error", "I clicked once but couldn't verify the effect.", interrupted=True)
        else:
            report("error", "The click was not sent.", interrupted=True)
    return True


def try_turn(text, report) -> bool:
    """False means untouched. Never allow fallback after proposing or sending a gesture."""
    if os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local":
        return False
    if shortcut := browser_close_shortcut(text):
        if preferences.load().get("reviewed_gestures") is not True:
            report("error", "Enable reviewed gestures in Freefall settings to close browser tabs.")
            return True
        try:
            _run_browser_close(shortcut, report)
        except InterruptedError as exc:
            report("error", str(exc) or "Tab closing was interrupted.", interrupted=True)
        except (OSError, ValueError, RuntimeError, ImportError):
            report("error", "I couldn't verify tab closing. Check the browser before trying again.", interrupted=True)
        return True
    intent = parse(text)
    if intent is None or preferences.load().get("reviewed_gestures") is not True:
        return False
    accessible_window = None
    if intent.kind == "click":
        accessible_window = _visual_click_window(intent)
        if accessible_window is None:
            return False
    if not gestures.available() or not os.environ.get("FREEFALL_VOICE_STOP_ID"):
        if intent.kind == "click":
            return False
        report("error", "Pointer control needs a supported display, remembered screen access and a stop shortcut.")
        return True
    try:
        outcome = _run(intent, report, accessible_window=accessible_window)
    except InterruptedError as exc:
        report("error", str(exc) or "Pointer control stopped.", interrupted=True)
    except ValueError as exc:
        # Only surface our own sanitized guidance. Never display raw portal,
        # image decoder or OCR errors (which may contain sensitive text).
        details = str(exc)
        if not details.startswith(
            (
                "I couldn't identify a unique",
                "Remember screen access",
                "The Freefall stop shortcut",
                "The foreground changed",
                "No fresh frame arrived",
                "Pointer gestures require",
                "This foreground window",
                "The reviewed position",
                "The proposed position",
                "The desktop portal could not restore",
                "Voice screen sharing was disabled",
                "That shortcut is supported only",
                "The desktop could not confirm the shortcut",
            )
        ):
            details = "Check screen access and the focused window."
        report("error", "I couldn't verify the gesture safely.", details, interrupted=True)
    except (OSError, RuntimeError, ImportError):
        report(
            "error",
            "I couldn't verify the gesture safely.",
            "Check screen access and the focused window.",
            interrupted=True,
        )
    else:
        past = {
            "click": "Clicked once",
            "move": "Moved the cursor",
            "scroll": "Scrolled",
            "drag": "Dragged once",
            "hold": "Held and released",
            "key": "Sent " + intent.subject.upper(),
        }
        if outcome.dispatched and outcome.verified:
            report("done", past[intent.kind] + ". " + outcome.evidence, screen_context=True)
        else:
            report(
                "error", "I sent the gesture but couldn't verify its effect.", "I won't repeat it.", interrupted=True
            )
    return True
