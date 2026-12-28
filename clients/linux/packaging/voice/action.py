"""Dispatch a single recognized voice command using a bounded JSON protocol."""

import inspect
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import time
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent))
import calculator
import command_learning
import dictation
import grounded
import local_actions
import media
import playlists
import point
from session_tasks import contains_dictation_request, dictation_leadin, launch_interruption
import speech_names
import spotify
import youtube


def __getattr__(name):
    # Calibration imports the speech runtime. Only reset needs it here.
    if name == "accent":
        import accent

        return accent
    raise AttributeError(name)


MAX_COMMAND = 4000
MAX_REQUEST = 64_000
MAX_EVENT = 32_000
INPUT_ACK_TIMEOUT = 1.5
INPUT_READY = b"freefall-input-ready-v1\n"
BEGIN_EVENTS = {"input_begin": "input_end", "capture_begin": "capture_end"}
GATE_EVENTS = set(BEGIN_EVENTS) | set(BEGIN_EVENTS.values())


class InputInterrupted(RuntimeError):
    """The coordinator did not authorize the pending desktop operation."""


class YoutubeTabChanged(InputInterrupted):
    """The original YouTube page is no longer active."""


def check_youtube_tab(guard):
    if guard is None:
        return
    try:
        current = guard() is True
    except Exception:
        current = False
    if not current:
        raise YoutubeTabChanged("The active YouTube tab changed.")


def read_exact_line(source, expected, *, timeout=INPUT_ACK_TIMEOUT):
    received = bytearray()
    deadline = time.monotonic() + timeout
    try:
        fd = source.fileno()
        while len(received) < len(expected):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
                break
            chunk = os.read(fd, len(expected) - len(received) + 1)
            if not chunk:
                break
            received.extend(chunk)
            if not expected.startswith(received):
                break
    except (OSError, ValueError):
        pass
    return received == expected


class InputGate:
    def __init__(self, report, source, *, enabled):
        self.report = report
        self.source = source
        self.enabled = enabled
        self.last_ticket = 0
        self.active = []

    def __call__(self, event, text=""):
        if not self.enabled:
            self.report(event, text, "")
            return
        if event in BEGIN_EVENTS:
            self.last_ticket += 1
            ticket = self.last_ticket
            self.report(event, "", "", ticket=ticket)
            self.wait_for_ack(ticket)
            self.active.append((BEGIN_EVENTS[event], ticket))
        elif event in GATE_EVENTS:
            if not self.active or self.active[-1][0] != event:
                raise InputInterrupted("Desktop control could not confirm that access ended.")
            self.report(event, "", "", ticket=self.active.pop()[1])

    def wait_for_ack(self, ticket):
        expected = f"allow {ticket}\n".encode("ascii")
        if not read_exact_line(self.source, expected):
            raise InputInterrupted("Desktop control was stopped before applying input.")


# These requests must not reach an unattended hosted UI action.
UNSAFE_REQUEST = re.compile(
    r"\b(?:sudo|chmod|chown|rm -rf|mkfs|format (?:the )?(?:disk|drive)|"
    r"factory reset|wipe (?:the )?(?:disk|drive)|delete (?:all|my)|"
    r"send (?:the |a |an )?(?:email|message)|purchase|transfer money|"
    r"enter (?:my |the )?(?:password|passphrase|pin))\b",
    re.IGNORECASE,
)
_TAB_CLOSE_MENTION = re.compile(
    r"\bclos(?:e|ing)\s+(?:all|every|this|the|my)\s+(?:the\s+|my\s+|current\s+|active\s+|browser\s+)*tabs?\b",
    re.I,
)
_MISSING_APP_ACTION_OBJECT = re.compile(
    r"(?:add|move|put|insert|copy|paste|drag|send|set) (?:for|to|in|into|on|with) "
    r"(?:(?:the|my) )?([\w .-]{1,80})"
)
_APP_ARITHMETIC_FRAGMENT = re.compile(r"(?:add|subtract|multiply|divide) (.{1,80})")
_ARITHMETIC_APP_SCOPE = re.compile(r"^(?:for|in|inside|on|using) (?:(?:the|my) )?")
_NON_APP_OPERAND = re.compile(r"\b(?:plus|minus|times|divided|by|from|with|in|on|for|to|and|then)\b")


def _ends_in_known_app(target):
    target = target.removesuffix(" application").removesuffix(" app")
    return local_actions.canonical_app_name(target) and any(
        target == name or target.endswith(" " + name) for name in local_actions.APP_ALIASES
    )


def _needs_app_action_detail(text):
    command = local_actions.clean(text)
    if match := _MISSING_APP_ACTION_OBJECT.fullmatch(command):
        return _ends_in_known_app(match[1])
    if match := _APP_ARITHMETIC_FRAGMENT.fullmatch(command):
        words = match[1].split()
        for index in range(1, len(words)):
            app = _ARITHMETIC_APP_SCOPE.sub("", " ".join(words[index:]), count=1)
            if (
                not _NON_APP_OPERAND.search(app)
                and _ends_in_known_app(app)
                and calculator.number(" ".join(words[:index])) is not None
            ):
                return True
    return False


POLITE_PREFIX = re.compile(
    r"^(?:(?:please|(?:can|could|would|will)\s+you|i want you to|actually|okay|ok|alright|all right|now|well|so|just|hey)[\s,:;.!?…—–-]+)+",
    re.IGNORECASE,
)
COMMAND_SEPARATOR = re.compile(
    r"(?:(?:[,;:—–]\s*|[.!?]\s+)(?:(?:and(?:\s+then)?|then)\b[\s,:;—–-]+)?|"
    r"\s+(?:and(?:\s+then)?|then)\b[\s,:;—–-]+)",
    re.I,
)
LOCAL_FAILURE = re.compile(
    r"^(?:Could not|I couldn't|Cannot|Choose |More than one app|"
    r"That desktop control (?:is unavailable|did not respond))"
    r"|\bCalculator could not be opened\b",
    re.IGNORECASE,
)


APP_SUFFIX = re.compile(r"(?:[, ]+(?:for me|please|if possible|instead))+[.!?]*$", re.I)
APP_NAME = re.compile(r"[\w .-]{1,80}", re.I)
APP_MODIFIER = re.compile(
    r"\b(?:and|then|with|to|but|not|never|instead|except|or|up|down|on|in|from|for|if|please|this|that|it)\b",
    re.I,
)
CORRECTION_MARKER = re.compile(r"^(?:no[ ,:]+(?:i (?:said|meant)|open(?: up)?)|i (?:said|meant))\b", re.I)
CORRECTION = re.compile(r"^(?:no[ ,:]+(?:i meant|i said|open(?: up)?)|i (?:said|meant))\b[ ,:]+(.+)$", re.I)


_SPOKEN_LAUNCH = re.compile(r"^((?:open|start|pull|fire) up|open|launch|start)\s+(.+)$", re.I)
_PAUSED_LAUNCH = re.compile(
    r"^(?:open(?: up)?|launch|start(?: up)?|pull up|fire up)"
    r"(?:\s*(?:\.{3}|…)|\s+(?:my|the|this|that|a|an)\s*(?:\.{3}|…))(?!\.)\s*",
    re.I,
)
_LAUNCH_PREFIX = re.compile(r"^(?:open|launch|start|pull up|fire up)\b", re.I)
_APP_QUESTION = "Which application should I open?"
_DICTATION_REASONS = frozenset(
    {"focus", "unsupported", "protected", "changed", "unverified", "rejected", "cancelled", "too_long", "mixed"}
)
_BROWSER_NAMES = {"browser", "web browser", "brave", "brave browser", "firefox"}
_LAUNCH_CORRECTION = re.compile(
    r"[,;.!?]\s*(?:(?:no|actually)[ ,:]+(?:open|launch|start|pull up|fire up|i said|i meant)|i said|i meant)\b",
    re.I,
)
_LAUNCH_REFERENCE = re.compile(
    r"\b(?:open(?:s|ing|ed)?|launch(?:es|ing|ed)?|start(?:s|ing|ed)?|bring\b[^,;.!?]{1,70}\bup)\b",
    re.I,
)
_LAUNCH_INFORMATION = re.compile(
    r"^(?:(?:mind\s+)?(?:how|why|what|which|where|when|who|tell me|explain|describe|define|"
    r"show me (?:how|why|what|which|where|when|whether)|say (?:the )?(?:words?|phrase)|"
    r"do you (?:want|need) me|do (?:you|we) (?:know|think|need)|did (?:you|i)|"
    r"(?:can|could|may|would|should) (?:i|we)|should you|is (?:my|the)|does (?:my|the))\b"
    r"|i (?:was|am) (?:only |just )?asking\b|"
    r"i (?:might|may|could|will|am going to|plan to|want to)\s+(?:open|launch|start)\b)",
    re.I,
)
_LAUNCH_WITHHELD = re.compile(
    r"^(?:do not|don['’]t|never|maybe|perhaps|if|unless|wait|hold off|"
    r"no[, ]+(?:wait|stop|cancel)|i don['’]t (?:want|think|know)|"
    r"i do not (?:want|think|know)|i (?:said|meant) i (?:do not|don['’]t))\b",
    re.I,
)
_LAUNCH_REVOKED = re.compile(
    r"(?:[,;.!?]|\b(?:and(?: then)?|then)\b)\s*"
    r"(?:actually\b[ ,:;]+)?"
    r"(?:no(?:\s+(?:wait|stop|cancel|never mind|nevermind))?\s*[,;.!?]|"
    r"(?:don['’]t|do not|never)\s+(?:open|launch|start)|"
    r"cancel(?: (?:it|that|this|the launch))?(?=$|[ ,;.!?])|"
    r"(?:never mind|nevermind|forget it|hold off)\b|(?:wait|stop)(?=$|[,;.!?]))",
    re.I,
)
_LAUNCH_LATER = re.compile(
    r"\b(?:unless|provided that|only (?:if|when|after)|not yet|some other time|"
    r"later(?: on)?|tomorrow|next (?:time|week|month)|"
    r"(?:when|once|after|before)\s+(?:i|you|we|they|the|my|it|this|that|someone|anyone)\b|"
    r"(?:in|after)\s+\d+\s+(?:seconds?|minutes?|hours?|days?)|"
    r"at\s+\d{1,2}(?::\d{2}|\s*(?:am|pm)))(?!\w)",
    re.I,
)
_LAUNCH_CONDITION = re.compile(
    r"\bif\s+(?!(?:possible|you can)(?=$|[,;.!?]|\s+(?:and|then)\b))",
    re.I,
)
_LAUNCH_INTRO = re.compile(
    r"^(?:i(?:['’]d| would)\b|it(?:['’]s| is) (?:ok|okay)\b|bring\b|get\b|mind\b)",
    re.I,
)
_QUOTED_LAUNCH_WORDS = re.compile(r"""“[^”]+”|"[^"]+"|‘[^’]+’|(?<!\w)'[^']+'(?!\w)""")
_DIRECT_OPEN_ACTION = re.compile(
    r"(?:open|launch|start) (?:the )?([\w .-]{1,80}?)(?:,? and(?: then)?|, then) "
    r"((?:click|press|tap|select|scroll|choose) .+)",
)
_ORDERED_PRESS_CANDIDATE = re.compile(
    r"^(?:(?:in|on) [^,;.!?]{1,70},?\s+)?(?:click|press)\b.+\b(?:then|followed by)\s+(?:click|press)\b",
    re.I,
)
_PLAYER_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,119}")
_KEY_VERB = re.compile(
    r"\b(press|hit|click|tap|hold(?: down)?|release|send|simulate|trigger|use|enter)\s+"
    r"(?:on\s+)?(?:the\s+)?",
    re.I,
)
_KEY_MODIFIER = r"(?:ctrl|control|shift|alt|option|super|meta|windows|win|command|cmd|fn)"
_KEY_SEPARATOR = r"(?:\s*[+,\-–]\s*|\s+(?:(?:plus|and)\s+)?)"
_SPECIAL_KEY = (
    r"(?:escape|esc|enter|return|backspace|delete|del|insert|tab|"
    r"page[ _-]?(?:up|down)|home|end|(?:left|right|up|down)(?: arrow)?|arrow (?:left|right|up|down)|"
    r"space(?: ?bar)?|print[ _-]?screen|(?:caps|scroll|num)[ _-]?lock|pause[ _-]?break|"
    r"f(?:[1-9]|1\d|2[0-4]))"
)
_KEY_BOUNDARY = r"(?=$|[\s.,!?;:'”\"()\]])"
_MODIFIER_CHORD = re.compile(
    rf"^{_KEY_MODIFIER}{_KEY_SEPARATOR}(?:{_KEY_MODIFIER}{_KEY_SEPARATOR})*"
    rf"(?:{_SPECIAL_KEY}|{_KEY_MODIFIER}|[a-z\d+=\/.-]){_KEY_BOUNDARY}",
    re.I,
)
_EXPLICIT_KEY = re.compile(
    rf"^(?:(?:keyboard\s+)?(?:shortcut|hotkey|key)\b|"
    rf"(?:[\w-]+\s+){{1,4}}(?:shortcut|hotkey)\b|"
    rf"(?:{_SPECIAL_KEY}|{_KEY_MODIFIER}|[a-z\d])['’”\"]?\s+key\b)",
    re.I,
)
_BARE_KEY = re.compile(rf"^(?:{_SPECIAL_KEY}|{_KEY_MODIFIER}){_KEY_BOUNDARY}", re.I)
_NAMED_CONTROL = re.compile(r"^\s+(?:button|control|entry|icon|menu|link|item|field)\b", re.I)
_LONG_PRESS_REQUEST = re.compile(r"^(?:(?:press|click|tap) and hold|long[ -]press)\b", re.I)
_HOLD_DURATION = re.compile(r"\b(?:for|until|while|seconds?|milliseconds?|indefinitely)\b", re.I)


def keyboard_request(text):
    """Distinguish a key or chord from an ordinary named UI control."""
    normalized = unicodedata.normalize("NFKC", text)
    if _MODIFIER_CHORD.fullmatch(normalized.strip(" .!?")):
        return True
    for directive in _KEY_VERB.finditer(normalized):
        target = normalized[directive.end() :]
        unquoted = target.lstrip("'\"“‘")
        if _MODIFIER_CHORD.match(unquoted) or _EXPLICIT_KEY.match(unquoted):
            return True
        if directive[1].casefold() in {"click", "tap", "use"}:
            continue
        key = _BARE_KEY.match(unquoted)
        if key and not _NAMED_CONTROL.match(unquoted[key.end() :].lstrip("'\"”’")):
            return True
    return False


def app_name(command):
    name = local_actions.launch_target(command)
    if name:
        return name
    match = re.fullmatch(r"(?:open|launch|start) (?:the )?([\w .-]{1,80})", local_actions.clean(command))
    if match:
        name = match[1].removesuffix(" app").strip()
        if speech_names.target_for(name):
            return name
    return ""


def launch_authority(text):
    """Keep words about launching separate from authority to launch."""
    request = POLITE_PREFIX.sub("", text.strip())
    scoped = re.sub(
        r"^in (?:the )?[^,;.!?]{1,70},\s*|"
        r"^look at (?:my|the|this) (?:desktop|screen|window)\s*(?:,\s*|and(?: then)?\s+)",
        "",
        request,
        count=1,
        flags=re.I,
    )
    request = POLITE_PREFIX.sub("", scoped)
    if not _LAUNCH_REFERENCE.search(request) or point.matches(request):
        return ""
    if _LAUNCH_INFORMATION.match(request):
        return "text"
    unquoted = _QUOTED_LAUNCH_WORDS.sub(" ", request)
    if not _LAUNCH_REFERENCE.search(unquoted):
        return ""
    if _LAUNCH_WITHHELD.match(unquoted):
        return "hold"
    if _LAUNCH_PREFIX.match(unquoted) or _LAUNCH_INTRO.match(unquoted):
        if _LAUNCH_REVOKED.search(unquoted) or _LAUNCH_LATER.search(unquoted):
            return "hold"
        first_step = re.split(r"\b(?:and|then)\b", unquoted, maxsplit=1, flags=re.I)[0]
        if _LAUNCH_CONDITION.search(first_step) and app_name(first_step) != "spot if i":
            return "hold"
    return ""


def normalize_spoken(text):
    """Strip conversational markers and normalize only explicit app requests."""
    command = POLITE_PREFIX.sub("", text.strip())
    match = _SPOKEN_LAUNCH.match(command)
    if not match:
        if _PAUSED_LAUNCH.match(command) and (target := local_actions.launch_target(command)):
            return "open " + target
        return command
    verb, target = match.groups()
    sequence = re.match(r"(.+?)(?=,? (?:and(?: then)?|then) )", target, re.I)
    if sequence:
        # Normalize only the first command here. Compound preflight normalizes
        # subsequent local commands independently.
        app_target = APP_SUFFIX.sub("", sequence[1])
        rest = target[sequence.end() :]
        next_step = re.match(r"(,? (?:and(?: then)?|then) )(.+)$", rest, re.I)
        if next_step:
            following = POLITE_PREFIX.sub("", next_step[2].strip())
            rest = next_step[1] + following
        target = app_target + rest
    else:
        app_target = target = APP_SUFFIX.sub("", target)
    launch = verb + " " + app_target
    if _PAUSED_LAUNCH.match(launch) and (target := local_actions.launch_target(launch)):
        return "open " + target + (rest if sequence else "")
    plain_target = app_target.strip(" .!?")
    name = re.sub(r"^(?:the )?", "", plain_target.casefold()).removesuffix(" app")
    if not APP_NAME.fullmatch(plain_target) or (
        APP_MODIFIER.search(plain_target) and not speech_names.target_for(name)
    ):
        return command
    # Keep the accepted standalone and compound browser-search spellings.
    # Other explicit app launches should shed their determiner before an
    # installed-app lookup or a subsequent goal uses the name.
    if re.fullmatch(r"(?:(?:my|the|a|this) )?(?:default )?(?:web )?browser", plain_target, re.I):
        if not (sequence and local_actions.is_browser_search(f"open {app_target}{rest}")):
            app_target = "web browser" if "web browser" in plain_target.casefold() else "browser"
    elif local_actions.launch_target(f"open {app_target}"):
        app_target = re.sub(r"^(?:my|this|that|a|an)\s+", "", app_target, flags=re.I)
    plain_target = app_target.strip(" .!?")
    if re.fullmatch(r"(?:the )?(?:you ?tube(?: music)?|gmail|github)(?: app)?", plain_target, re.I):
        app_target = re.sub(r" app(?=[.!?]*$)", "", app_target, flags=re.I)
        app_target = re.sub(r"\byou tube\b", "YouTube", app_target, flags=re.I)
    elif called := re.fullmatch(r"(?:the )?(?:app|application) (?:called|named) (.+)", plain_target, re.I):
        if local_actions.launch_target(f"open {called[1]}") or speech_names.target_for(called[1]):
            app_target = called[1]
    if sequence:
        target = app_target + rest
    else:
        target = app_target
    if " " in verb:
        verb = "open"
    return verb + " " + target


def normalize_dictation(text):
    """Recognize spoken command punctuation without forwarding dictated content."""
    request = dictation_leadin(text)
    if request is None:
        return None
    verb, payload = request
    if verb == "type":
        # "type this:" is a command marker; uppercase "This" without an
        # intervening marker may be the first word of the literal payload.
        this = re.match(r"\s+this(?=$|[^\w])", payload)
        marked_this = re.match(r"\s+this(?=\s*[:,;—–-])", payload, re.I)
        if marker := marked_this or this:
            payload = payload[marker.end() :]
    # A comma or colon often separates Whisper's command and payload.
    # Preserve punctuation within the payload and preserve its letter case.
    payload = payload.lstrip(" \t,:;—–-")
    if not payload.strip(" .!?"):
        return ""
    return "dictate " + payload


def command_parts(text):
    return COMMAND_SEPARATOR.split(text.strip())


def has_compound_dictation(text):
    """Treat literal and politely phrased dictation within a sequence as private."""
    return dictation_leadin(text) is None and (
        contains_dictation_request(text) or any(dictation_leadin(part) is not None for part in command_parts(text)[1:])
    )


def compound_commands(text):
    """Validate every step of a bounded local sequence before acting."""
    value = local_actions.clean(text)
    parts = re.split(r"(?:,\s*|\s+)(?:and(?:\s+then)?|then)\s+", text, flags=re.I)
    parts = [local_actions.clean(normalize_spoken(part)) for part in parts]
    if len(parts) < 2:
        return None

    # Never forward explicit dictated content following a second action.
    if has_compound_dictation(text):
        return []
    if local_actions.is_browser_search(text):
        # Opening a browser and searching is one intentional operation.
        # An additional explicit sequence is outside the supported grammar.
        if re.search(r"\s+and\s+then\s+|,\s*then\s+", value):
            return []
        return None

    # Ordinary questions may contain the conjunction naturally.
    # Only handle a multi-step request if it starts with a desktop command.
    if not re.match(r"^(?:open|launch|start|switch to|focus|bring up|set|turn|volume|brightness)\b", parts[0]):
        return None

    if not 2 <= len(parts) <= 5:
        return []
    commands = []
    for part in parts:
        app = re.fullmatch(r"(open|launch|start|switch to|focus|bring up) (?:the )?([\w .-]{1,80})", part)
        if app:
            verb, name = app.groups()
            opening = verb in {"open", "launch", "start"}
            name = app_name(part) if opening else name.removesuffix(" app").strip()
            if not opening and name in {"terminal", "kitty"}:
                return []
            if name in local_actions.APP_ALIASES or (opening and name in {"browser", "web browser"}):
                commands.append(("open " if opening else "focus ") + name)
                continue
        setting = re.fullmatch(
            r"(?:set |turn )?(?:the )?(volume|brightness) (?:to )?"
            r"([a-z0-9 -]+?)(?: ?(?:percent|%))?",
            part,
        )
        if setting:
            subject, amount_text = setting.groups()
            amount = local_actions.number(amount_text)
            if amount is not None and (0 if subject == "volume" else 10) <= amount <= 100:
                commands.append(f"set {subject} to {amount} percent")
                continue
        return []
    return commands


def browser_handoff(text):
    """Recognize one browser launch followed by an action on its current page."""
    parts = command_parts(text)
    if len(parts) != 2:
        return None
    launch, goal = (normalize_spoken(part) for part in parts)
    browser = app_name(launch)
    if browser not in _BROWSER_NAMES or re.search(r"\byou ?tube\b", goal, re.I):
        return None
    intent = youtube.intent(goal)
    if intent is None or intent[0] != "visible" or intent[1] not in {"", "contextual"}:
        return None
    return browser, goal


def input_call(control, operation, *args, **kwargs):
    """Mark a direct desktop call so a fresh wake can interrupt it."""
    if control is None:
        return operation(*args, **kwargs)
    control("input_begin", "")
    try:
        return operation(*args, **kwargs)
    finally:
        control("input_end", "")


def input_report_call(control, operation, text, report, *args, **kwargs):
    """Keep synchronous handlers' final reply behind the input release."""
    if control is None:
        return operation(text, report, *args, **kwargs)
    terminal = None

    def defer(event, *fields, **metadata):
        nonlocal terminal
        if event in {"done", "error", "clarify_channel"}:
            if terminal is None or (
                event == "error" and (terminal[0] == "done" or metadata.get("interrupted") is True)
            ):
                terminal = event, fields, metadata
        elif terminal is None:
            report(event, *fields, **metadata)

    handled = input_call(control, operation, text, defer, *args, **kwargs)
    if terminal is None:
        return handled
    event, fields, metadata = terminal
    report(event, *fields, **metadata)
    return True


def reviewed_input_available(control):
    return local_backend() and isinstance(control, InputGate) and control.enabled


def desktop_reporter(report, control):
    """Pass desktop access phases through the coordinator's input gate."""

    def desktop_report(event, message, detail="", **metadata):
        if event in GATE_EVENTS:
            control(event, "")
        else:
            report_metadata(report, event, message, detail, **metadata)

    return desktop_report


def visual_annotation_anchor(subject, report, control):
    """Find a missing accessible annotation target without sending input."""
    try:
        from desktop_turn import annotation_anchor
    except ModuleNotFoundError as exc:
        if exc.name != "desktop_turn":
            raise
        return None
    try:
        return annotation_anchor(subject, desktop_reporter(report, control))
    except InterruptedError as exc:
        raise InputInterrupted("Desktop annotation was stopped.") from exc


def reviewed_input(text, report, control):
    """Hand off one supervised operation without retrying ambiguous results."""
    if not reviewed_input_available(control):
        return False
    try:
        from desktop_turn import try_turn
    except ModuleNotFoundError as exc:
        if exc.name != "desktop_turn":
            raise
        return False

    handled = try_turn(text, desktop_reporter(report, control))
    if handled is not True and handled is not False:
        report("error", "Freefall could not verify the desktop gesture. I won't retry it.")
    return handled is not False


def _glyph_configured():
    return bool(os.environ.get("FREEFALL_GLYPH_SHELL", "").strip())


def _visible_app_launch(name, report, *, draft=None, recognize_spoken_app=False):
    import gestures
    import preferences
    from desktop_turn import _countdown_enabled
    from freefall_voice import SessionLockCheck, voice_screen_requested
    from gesture_review import review_launch
    from native_view import View

    lock = SessionLockCheck()

    def enabled():
        return voice_screen_requested() and preferences.load().get("reviewed_gestures") is True

    if not enabled() or not os.environ.get("FREEFALL_VOICE_STOP_ID"):
        report("error", "Visible app launch needs remembered screen access, reviewed gestures and a stop shortcut.")
        return
    if lock(immediate=True):
        raise InputInterrupted("The desktop is locked.")
    try:
        entry = local_actions.glyph_entry(name)
        if (
            recognize_spoken_app
            and draft is None
            and isinstance(entry, local_actions.MissingApp)
            and entry.name == name
        ):
            key = speech_names.key_for(name)
            if speech_names.valid_key(key):
                alternative = speech_names.recall(key) or speech_names.target_for(name)
                if alternative and alternative != name and local_actions.canonical_app_name(alternative):
                    resolved = local_actions.glyph_entry(alternative)
                    if isinstance(resolved, tuple):
                        entry = resolved
                if isinstance(entry, local_actions.MissingApp):
                    report_metadata(
                        report,
                        "error",
                        str(entry),
                        "Say “No, I meant …” with the correct app name.",
                        unknown_app_key=key,
                    )
                    return
        if not isinstance(entry, tuple):
            report("error", str(entry))
            return
        if draft is not None and not local_actions.eligible_glyph_draft_entry(entry):
            report("error", "That app is unavailable for opening and typing a local draft.")
            return
        _, display_name, _ = entry
        if (
            not isinstance(display_name, str)
            or not 1 <= len(display_name) <= 64
            or " ".join(display_name.split()) != display_name
            or any(unicodedata.category(char).startswith("C") for char in display_name)
        ):
            report("error", "Could not display the full app name for a safe launch review.")
            return
        target = gestures.capture_target(locked=lock)
        with View(target, report) as view:
            countdown = _countdown_enabled()
            approval_clock = None
            expected_window = None

            def cancelled(*, immediate=False):
                if view.cancelled() or lock(immediate=immediate) or not voice_screen_requested():
                    return True
                options = preferences.load()
                return options.get("reviewed_gestures") is not True or (
                    countdown and options.get("action_countdown") is not True
                )

            def observe():
                if cancelled(immediate=True):
                    raise gestures.GestureInterrupted("Application launch stopped.")

            def check_approval():
                if approval_clock is not None:
                    elapsed = time.monotonic() - approval_clock[0]
                    boot_elapsed = time.clock_gettime(time.CLOCK_BOOTTIME) - approval_clock[1]
                    if not (0 <= elapsed < 3 and abs(boot_elapsed - elapsed) <= 0.25):
                        raise gestures.GestureInterrupted(
                            "The app launch approval expired. Check the desktop before asking again."
                        )

            def check():
                observe()
                check_approval()

            def remember_window(identity):
                nonlocal expected_window
                if (
                    expected_window is not None
                    or type(identity) is not tuple
                    or len(identity) != 3
                    or not isinstance(identity[0], str)
                    or not gestures.WINDOW_ADDRESS.fullmatch(identity[0])
                    or type(identity[1]) is not int
                    or identity[1] <= 1
                    or type(identity[2]) is not int
                    or identity[2] <= 0
                ):
                    raise gestures.GestureInterrupted("Could not bind the new app window.")
                observe()
                expected_window = identity

            def check_draft():
                check_approval()
                if cancelled():
                    raise gestures.GestureInterrupted("Application launch stopped.")
                if expected_window is None or local_actions.glyph_foreground_identity(entry) != expected_window:
                    raise gestures.GestureInterrupted("The new app window changed before the draft could be verified.")
                # The compositor read also takes time. Check the original
                # approval immediately before delivering any literal text.
                check()

            check()
            if not target.same_view(gestures.capture_target(locked=lock)):
                raise gestures.GestureInterrupted("Your active window changed before the launch review.")
            report(
                "status",
                f"Open {display_name} and type a draft?" if draft is not None else f"Open {display_name}?",
                "Runs after the countdown unless you cancel" if countdown else "Approve or cancel in the review card",
            )
            if not review_launch(
                target,
                display_name,
                cancelled=cancelled,
                countdown_allowed=_countdown_enabled if countdown else None,
                **({"draft": True} if draft is not None else {}),
            ):
                raise gestures.GestureInterrupted("Application launch cancelled.")
            approval_clock = time.monotonic(), time.clock_gettime(time.CLOCK_BOOTTIME)
            check()
            if not target.same_view(gestures.capture_target(locked=lock)):
                raise gestures.GestureInterrupted("The desktop changed before the approved launch.")
            answer = local_actions.launch_glyph_entry(
                entry,
                check=check,
                observe=observe,
                progress=lambda text: report("status", text),
                **({"remember_window": remember_window} if draft is not None else {}),
            )
            if draft is not None and answer.startswith("Opened "):
                if expected_window is None:
                    raise gestures.GestureInterrupted("The new app window was not verified.")
                check()
                report("status", "Checking for an empty draft field")
                if dictation.insert_draft(draft, expected_window, check_draft) is True:
                    report("done", f"Opened {display_name} and typed the draft.")
                else:
                    report("error", "Could not verify the draft. Check the new app before asking again.")
                return
    except InterruptedError as exc:
        if draft is not None:
            raise InputInterrupted(
                "The draft was stopped or unverified. Check the desktop before asking again."
            ) from None
        raise InputInterrupted(str(exc) or "Application launch stopped.") from exc
    except (ImportError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        message = "Could not verify the draft." if draft is not None else "Could not verify the visible app launch."
        report("error", message, "Check the desktop before asking again.")
        return
    if draft is not None:
        report("error", answer if not answer.startswith(("Opened ", "Focused ")) else "Could not verify the draft.")
    elif answer.startswith(("Opened ", "Focused ")):
        report("done", str(answer), player=getattr(answer, "player", ""))
    else:
        report("error", answer)


def execute_compound(commands, report, *, control=None):
    if not commands:
        report("error", "I couldn't identify a supported local sequence.", "Try one command at a time.")
        return
    completed = []
    for index, command in enumerate(commands, 1):
        report("status", f"Running action {index} of {len(commands)}")
        answer = input_call(control, local_actions.perform, command)
        if answer is None or LOCAL_FAILURE.search(answer):
            detail = " ".join(completed)
            if index == 1:
                detail = (
                    "The second action was skipped." if len(commands) == 2 else "The remaining actions were skipped."
                )
            report("error", answer or "Could not complete that action.", detail)
            return
        completed.append(answer)
    report("done", " ".join(completed))


def valid_player(value):
    return (
        isinstance(value, str)
        and _PLAYER_NAME.fullmatch(value) is not None
        and value.casefold().removeprefix("org.mpris.mediaplayer2.").split(".")[0]
        not in {"playerctld", "playerctl", "mpris-proxy", "proxy", "mpris_proxy"}
    )


def local_backend():
    return os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"


def clean_conversation(value):
    if value is not None and local_backend():
        from conversation import clean_turn

        return clean_turn(value)
    return None


def _valid_typed_continuation(value, *, voice, personal, correction_key, previous_command):
    return type(value) is bool and (
        not value
        or (voice is False and personal is False and local_backend() and not correction_key and not previous_command)
    )


def _grounded_context_is_clean(
    *, voice, typed_continuation, personal, preferred, screen_context, conversation, correction_key, previous_command
):
    return (
        local_backend()
        and ((voice is True and typed_continuation is False) or (voice is False and typed_continuation is True))
        and personal is False
        and preferred == ""
        and screen_context is False
        and conversation is None
        and correction_key == ""
        and previous_command == ""
    )


# Broad lead-ins avoid storage imports on ordinary desktop commands. Actual
# memory/history grammars remain in their respective modules.
_MEMORY_LEAD = re.compile(
    r"(?:remember\b|forget\b|clear\s+memor(?:y|ies)\b|"
    r"(?:show|list)\s+(?:my\s+)?(?:personal\s+)?memories\b|"
    r"what\s+do\s+you\s+(?:remember|know\s+about\s+me)\b|"
    r"do\s+you\s+remember\s+(?:my|what\s+i|about\s+me|anything\s+about\s+me)\b|"
    r"what\s+my\s+(?:name|favou?rite|preferred|project)\b|"
    r"what\s+i(?:\s+(?:prefer|like|study|am\s+studying)|['’]m\s+studying)\b|"
    r"what(?:'s|’s|\s+is)\s+my\s+(?:name|favou?rite|preferred|project)\b|"
    r"how\s+should\s+you\s+address\s+me\b|what\s+should\s+you\s+call\s+me\b|"
    r"what\s+do\s+i\s+(?:prefer|like|study)\b|"
    r"what\s+are\s+my\s+(?:preferences|likes)\b|"
    r"what\s+am\s+i\s+(?:studying|learning)\b|"
    r"my\s+(?:name|favou?rite|preferred|project|preferences|likes)\b|"
    r"i(?:\s+(?:like|love|dislike|do\s+not\s+like|don't\s+like|don’t\s+like|hate|prefer|"
    r"enjoy|study|use|speak|collect)|(?:\s+am|['’]m)\s+(?:studying|called|a|an|learning))\b)",
    re.I,
)
_MEMORY_TELL = re.compile(r"^tell\s+me\s+(?:please\s+)?", re.I)
_HISTORY_LEAD = re.compile(
    r"(?:search\s+(?:(?:my|our)\s+)?conversations\b|"
    r"what\s+did\s+we\s+(?:discuss|talk)\s+about\b|"
    r"what\s+was\s+our\s+last\s+conversation\b)",
    re.I,
)
_LEGACY_CORRECTION_RESET = {
    "forget my voice corrections",
    "forget my corrections",
    "forget my app corrections",
}


def handle_personal_request(text, report, *, personal):
    command = POLITE_PREFIX.sub("", text.strip())
    # Legacy correction resets and literal dictation still use their
    # existing local handlers.
    memory_candidate = command.lstrip(" .!?")
    if _MEMORY_LEAD.match(_MEMORY_TELL.sub("", memory_candidate)):
        if local_actions.clean(command) in _LEGACY_CORRECTION_RESET:
            return False
        from personal_memory import handle, is_request

        kwargs = {"auto": True}
    elif _HISTORY_LEAD.match(command):
        from chat_history import handle, is_request

        kwargs = {}
    else:
        return False
    if has_compound_dictation(command):
        report("error", "Dictation must be a separate command.")
        return True
    if not personal or not local_backend():
        report("error", "Use the local keyboard assistant or enable Voice access to memory in your local profile.")
        return True
    try:
        answer = handle(command, **kwargs) if is_request(command) else None
    except (OSError, ValueError):
        answer = None
    if answer is None:
        report("error", "Use a supported local memory or conversation history request.")
    else:
        report("done", answer)
    return True


def emit(
    event,
    text="",
    detail="",
    *,
    player="",
    screen_context=False,
    unknown_app_key="",
    local_chat=False,
    clarify_channel=False,
    clarify_app=False,
    dictation_reason="",
    interrupted=False,
    retain_media_context=False,
    instruction=None,
    ticket=None,
):
    payload = {"event": event, "text": text, "detail": detail}
    if event == "done" and valid_player(player):
        payload["player"] = player
    if event == "done" and screen_context is True:
        payload["screen_context"] = True
    if event == "done" and local_chat is True and local_backend() and screen_context is not True:
        payload["local_chat"] = True
    if event == "error" and speech_names.valid_key(unknown_app_key):
        payload["unknown_app_key"] = unknown_app_key
    if event == "error" and clarify_channel is True and local_backend() and screen_context is not True:
        payload["clarify_channel"] = True
    if (
        event == "error"
        and text == _APP_QUESTION
        and clarify_app is True
        and local_backend()
        and screen_context is not True
    ):
        payload["clarify_app"] = True
    if event == "error" and isinstance(dictation_reason, str) and dictation_reason in _DICTATION_REASONS:
        payload["dictation_reason"] = dictation_reason
    if event == "error" and interrupted is True:
        payload["interrupted"] = True
    if event == "error" and retain_media_context is True and interrupted is not True:
        payload["retain_media_context"] = True
    if event == "ink" and isinstance(instruction, dict):
        payload["instruction"] = instruction
    if event in GATE_EVENTS and type(ticket) is int and ticket > 0:
        payload["ticket"] = ticket
    print(json.dumps(payload), flush=True)


def report_metadata(report, event, text, detail="", **metadata):
    """Preserve the legacy positional callback contract while forwarding supported metadata."""
    if event in ("done", "error"):
        metadata = {
            key: value
            for key, value in metadata.items()
            if (
                event == "done"
                and (
                    (key == "player" and valid_player(value))
                    or (key == "screen_context" and value is True)
                    or (
                        key == "local_chat"
                        and value is True
                        and local_backend()
                        and metadata.get("screen_context") is not True
                    )
                )
            )
            or (
                event == "error"
                and (
                    (key == "unknown_app_key" and speech_names.valid_key(value))
                    or (key == "unresolved_navigation_declined" and value is True)
                    or (key == "interrupted" and value is True)
                    or (key == "retain_media_context" and value is True and metadata.get("interrupted") is not True)
                    or (
                        key == "clarify_channel"
                        and value is True
                        and local_backend()
                        and metadata.get("screen_context") is not True
                    )
                    or (
                        key == "clarify_app"
                        and text == _APP_QUESTION
                        and value is True
                        and local_backend()
                        and metadata.get("screen_context") is not True
                    )
                    or (key == "dictation_reason" and isinstance(value, str) and value in _DICTATION_REASONS)
                )
            )
        }
        if metadata:
            try:
                parameters = inspect.signature(report).parameters
                if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                    metadata = {
                        key: value
                        for key, value in metadata.items()
                        if key in parameters
                        and parameters[key].kind
                        in (
                            inspect.Parameter.POSITIONAL_OR_KEYWORD,
                            inspect.Parameter.KEYWORD_ONLY,
                        )
                    }
            except (ValueError, TypeError):
                metadata = {}
            if metadata:
                report(event, text, detail, **metadata)
                return
    report(event, text, detail)


def valid_youtube_target(target):
    return (
        isinstance(target, tuple)
        and len(target) == 2
        and type(target[0]) is int
        and target[0] > 1
        and isinstance(target[1], str)
        and re.fullmatch(r"0x[0-9a-fA-F]+", target[1]) is not None
    )


def valid_spotify_target(target):
    return valid_youtube_target(target) and int(target[1], 16) > 0


def hosted(
    text,
    report=emit,
    *,
    screen_context=False,
    youtube_target=None,
    youtube_watch_id=None,
    youtube_guard=None,
    spotify_target=None,
    unresolved_navigation=False,
    conversation=None,
    personal=False,
    control=None,
):
    if isinstance(text, str) and (dictation_leadin(text) is not None or has_compound_dictation(text)):
        report_metadata(report, "error", "Dictation must be a separate command.", dictation_reason="mixed")
        return
    if isinstance(text, str) and launch_authority(text) == "hold":
        report("error", "Say one application to open when you're ready.")
        return
    if type(personal) is not bool:
        report("error", "Freefall received an invalid personal request.")
        return
    if spotify_target is not None and (
        not valid_spotify_target(spotify_target)
        or not isinstance(text, str)
        or not playlists.VISIBLE_REQUEST.fullmatch(text)
        or youtube_target is not None
        or youtube_watch_id is not None
        or unresolved_navigation
    ):
        report("error", "Could not verify the Spotify window.")
        return
    if type(unresolved_navigation) is not bool or (
        unresolved_navigation
        and (
            youtube_target is not None
            or youtube_watch_id is not None
            or not local_actions.valid_unresolved_navigation(text)
        )
    ):
        report("error", "Could not verify the requested interface action.")
        return
    if youtube_target is not None and not valid_youtube_target(youtube_target):
        report("error", "Could not verify the YouTube window.")
        return
    if youtube_watch_id is not None and (
        youtube_target is None
        or not isinstance(youtube_watch_id, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{11}", youtube_watch_id) is None
        or re.fullmatch(
            r"In YouTube, click the (?:Full screen|Exit full screen|Theater mode|Default view) button on the video player",
            text,
            re.I,
        )
        is None
    ):
        report("error", "Could not verify the YouTube video.")
        return
    unscoped = (
        not screen_context
        and youtube_target is None
        and youtube_watch_id is None
        and spotify_target is None
        and not unresolved_navigation
    )
    conversation = clean_conversation(conversation) if unscoped else None
    personal = personal is True and local_backend() and unscoped
    root = Path(os.environ.get("FREEFALL_ROOT", str(Path.home() / ".local/opt/freefall")))
    script = Path(__file__).resolve().with_name("hosted.py")
    relay_gate = isinstance(control, InputGate) and control.enabled
    if youtube_guard is not None and (
        not callable(youtube_guard) or not relay_gate or not youtube_target or not local_backend()
    ):
        report("error", "Could not guard input to the current YouTube tab.")
        return
    argv = [str(root / "venv/bin/python"), "-I", "-u", str(script)]
    if relay_gate:
        argv.append("--input-gate")
    terminal = None
    last_child_ticket = 0
    child_tickets = []
    try:
        check_youtube_tab(youtube_guard)
        # Keep the child in the caller's process group for immediate cancellation.
        with subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
        ) as process:
            if relay_gate and not read_exact_line(process.stdout, INPUT_READY, timeout=3.0):
                process.terminate()
                raise InputInterrupted("The installed desktop controller could not confirm its input channel.")
            request = {"text": text}
            if screen_context is True:
                request["screen_context"] = True
            if youtube_target is not None:
                request["youtube_target"] = youtube_target
            if youtube_watch_id is not None:
                request["youtube_watch_id"] = youtube_watch_id
            if spotify_target is not None:
                request["spotify_target"] = spotify_target
            if unresolved_navigation:
                request["unresolved_navigation"] = True
            if conversation is not None:
                request["conversation"] = conversation
            if personal:
                request["personal"] = True
            if relay_gate:
                request["input_gate"] = True
            process.stdin.write(json.dumps(request) + "\n")
            if relay_gate:
                process.stdin.flush()
            else:
                process.stdin.close()
            while line := process.stdout.readline(MAX_EVENT + 1):
                if len(line) > MAX_EVENT:
                    process.terminate()
                    break
                try:
                    event = json.loads(line)
                    kind = event["event"]
                    message, detail = event["text"], event.get("detail", "")
                    if not isinstance(message, str) or not isinstance(detail, str):
                        continue
                except (ValueError, KeyError, TypeError):
                    continue
                if terminal is not None:
                    continue
                if kind in ("input_begin", "input_end") and control is not None:
                    try:
                        if relay_gate:
                            child_ticket = event.get("ticket")
                            if type(child_ticket) is not int or child_ticket <= 0:
                                raise InputInterrupted("Desktop control did not confirm its input request.")
                            if kind == "input_begin":
                                if child_ticket != last_child_ticket + 1:
                                    raise InputInterrupted("Desktop control sent an out-of-order input request.")
                                check_youtube_tab(youtube_guard)
                                last_child_ticket = child_ticket
                                control(kind, "")
                                try:
                                    # The supervisor may have waited before granting its ticket.
                                    # Read the active tab again just before releasing the child.
                                    check_youtube_tab(youtube_guard)
                                except YoutubeTabChanged:
                                    control("input_end", "")
                                    raise
                                child_tickets.append(child_ticket)
                                process.stdin.write(f"allow {child_ticket}\n")
                                process.stdin.flush()
                            else:
                                if not child_tickets or child_tickets[-1] != child_ticket:
                                    raise InputInterrupted("Desktop control could not confirm that input was released.")
                                child_tickets.pop()
                                control(kind, "")
                        else:
                            control(kind, "")
                    except YoutubeTabChanged:
                        process.terminate()
                        while child_tickets:
                            child_tickets.pop()
                            control("input_end", "")
                        raise
                    except (InputInterrupted, OSError):
                        process.terminate()
                        raise InputInterrupted("Desktop control was stopped before applying more input.") from None
                elif kind == "status":
                    report(kind, message, detail)
                elif kind in ("done", "error"):
                    terminal = (
                        kind,
                        message,
                        detail,
                        event.get("screen_context") is True,
                        unresolved_navigation and event.get("unresolved_navigation_declined") is True,
                        kind == "done"
                        and local_backend()
                        and event.get("local_chat") is True
                        and event.get("screen_context") is not True
                        and not screen_context
                        and youtube_target is None
                        and youtube_watch_id is None
                        and spotify_target is None
                        and not unresolved_navigation,
                        kind == "error" and event.get("interrupted") is True,
                    )
            result = process.wait()
    except InputInterrupted as exc:
        report_metadata(report, "error", str(exc), interrupted=True)
        return
    except (OSError, ValueError, subprocess.SubprocessError):
        result = -1
    if terminal and (result == 0 or terminal[0] == "error"):
        report_metadata(
            report,
            *terminal[:3],
            screen_context=terminal[3],
            unresolved_navigation_declined=terminal[4],
            local_chat=terminal[5],
            interrupted=terminal[6],
        )
    else:
        report("error", "Freefall couldn't complete that request.", "Try saying it again.")


def dispatch(
    text,
    report=emit,
    *,
    preferred="",
    screen_context=False,
    correction_key="",
    voice=False,
    typed_continuation=False,
    previous_command="",
    conversation=None,
    point_ref=None,
    personal=False,
    _local_only=False,
    control=None,
):
    """Run the first matching handler; never retry a completed local operation."""
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > MAX_COMMAND
        or any(unicodedata.category(char) == "Cc" for char in text)
    ):
        report("error", "Say a short command to Freefall.")
        return
    if type(personal) is not bool:
        report("error", "Freefall received an invalid personal request.")
        return
    if launch_interruption(text):
        report("done", "No app launch was started.")
        return
    grounded_phrase = grounded.matches(text)
    if point_ref is not None or grounded_phrase:
        if (
            not grounded_phrase
            or not grounded.valid(point_ref)
            or not reviewed_input_available(control)
            or _local_only
            or not _grounded_context_is_clean(
                voice=voice,
                typed_continuation=typed_continuation,
                personal=personal,
                preferred=preferred,
                screen_context=screen_context,
                conversation=conversation,
                correction_key=correction_key,
                previous_command=previous_command,
            )
        ):
            report("error", grounded.FAILURE)
            return
        try:
            from desktop_turn import try_grounded

            if try_grounded(text, point_ref, desktop_reporter(report, control)) is not True:
                report("error", grounded.FAILURE)
        except (InputInterrupted, InterruptedError):
            report_metadata(report, "error", "Target click stopped. Point to it again.", interrupted=True)
        except (ImportError, OSError, RuntimeError, TypeError, ValueError):
            report("error", grounded.FAILURE)
        return
    if not _valid_typed_continuation(
        typed_continuation,
        voice=voice,
        personal=personal,
        correction_key=correction_key,
        previous_command=previous_command,
    ) or (
        typed_continuation
        and (_local_only or type(screen_context) is not bool or (preferred != "" and not valid_player(preferred)))
    ):
        report("error", "Freefall received an invalid keyboard follow-up.")
        return
    if typed_continuation:
        conversation = clean_conversation(conversation) if not screen_context else None
    # Classify the original words first. Neither memory nor the planner gets
    # a mixed request containing literal text for a field.
    original = text
    dictation_text = normalize_dictation(original)
    if dictation_text == "":
        report("error", "Say what you want to type after the dictation command.")
        return
    if dictation_text is None and has_compound_dictation(original):
        from draft_request import parse as parse_app_draft

        plan = parse_app_draft(original)
        if (
            plan is not None
            and voice is True
            and typed_continuation is False
            and personal is False
            and screen_context is False
            and preferred == ""
            and conversation is None
            and not correction_key
            and not previous_command
            and not _local_only
            and reviewed_input_available(control)
            and _glyph_configured()
        ):
            draft_app, draft_text = plan
            if draft_app not in local_actions.SITES and local_actions.canonical_app_name(draft_app):
                try:
                    input_report_call(control, _visible_app_launch, draft_app, report, draft=draft_text)
                except InputInterrupted:
                    report_metadata(
                        report,
                        "error",
                        "Could not verify the draft. Check the desktop before asking again.",
                        interrupted=True,
                        dictation_reason="cancelled",
                    )
                return
        report_metadata(report, "error", "Dictation must be a separate command.", dictation_reason="mixed")
        return
    if dictation_text is None and handle_personal_request(text, report, personal=personal and not _local_only):
        return
    text = normalize_spoken(text)
    if not text:
        report("error", "Say a short command to Freefall.")
        return
    preferred = preferred if valid_player(preferred) else ""
    screen_context = screen_context is True
    authority = launch_authority(original) if dictation_text is None else ""
    if authority == "hold":
        report("error", "Say one application to open when you're ready.")
        return
    # Dictation is a distinct local operation. Preserve its literal payload
    # and do not send it to any hosted service even if local insertion fails.
    if _LAUNCH_PREFIX.match(text) and _LAUNCH_CORRECTION.search(text):
        report("error", "Say one application to open.")
        return
    launch_kind, target = "", ""
    if dictation_text is None and authority != "text":
        raw_launch = local_actions.launch_request(original)
        launch = (
            raw_launch
            if raw_launch is not None and raw_launch[0] == "rejected"
            else (local_actions.launch_request(text) or raw_launch)
        )
        if launch is not None:
            launch_kind, target = launch
    if launch_kind == "incomplete":
        report_metadata(
            report,
            "error",
            _APP_QUESTION,
            clarify_app=voice is True and not _local_only and not screen_context,
        )
        return
    if launch_kind == "rejected":
        report("error", "Say which application to open in a separate command.")
        return
    if launch_kind == "verified":
        if not local_actions.known_app(target):
            report("error", "Name the installed application you want to open.")
            return
        text = f"open {target}"
    if launch_kind == "app" and local_actions.launch_target(text) != target:
        text = f"open {target}"
    sequence = _DIRECT_OPEN_ACTION.fullmatch(local_actions.clean(text))
    if sequence and len(command_parts(sequence[2])) != 1:
        report("error", "Say one action after opening an application.")
        return

    def hosted_request(
        command,
        callback,
        *,
        youtube_target=None,
        youtube_watch_id=None,
        youtube_guard=None,
        spotify_target=None,
        unresolved_navigation=False,
        allow_conversation=False,
    ):
        if _local_only:
            callback("error", "That correction cannot be completed by a local command.")
            return
        context = {}
        if control is not None and authority != "text":
            context["control"] = control
        if screen_context:
            context["screen_context"] = True
        if youtube_target is not None:
            context["youtube_target"] = youtube_target
        if youtube_watch_id is not None:
            context["youtube_watch_id"] = youtube_watch_id
        if youtube_guard is not None:
            context["youtube_guard"] = youtube_guard
        if spotify_target is not None:
            context["spotify_target"] = spotify_target
        if unresolved_navigation:
            context["unresolved_navigation"] = True
        if (
            allow_conversation
            and not screen_context
            and youtube_target is None
            and youtube_watch_id is None
            and spotify_target is None
            and not unresolved_navigation
            and not correction_key
            and not previous_command
        ):
            if voice is True or typed_continuation:
                turn = clean_conversation(conversation)
                if turn is not None:
                    context["conversation"] = turn
            if personal and local_backend() and not typed_continuation:
                context["personal"] = True
        if isinstance(control, InputGate) and control.active:

            def nested_report(event, message, detail="", **metadata):
                if event == "error" and metadata.get("interrupted") is True:
                    raise InputInterrupted(message)
                report_metadata(callback, event, message, detail, **metadata)

            hosted(command, nested_report, **context)
        else:
            hosted(command, callback, **context)

    def spotify_report(event, message, detail=""):
        report_metadata(report, event, message, detail, player="spotify")

    def media_report(event, message, detail="", *, player="", retain_media_context=False):
        report_metadata(
            report, event, message, detail, player=player, retain_media_context=retain_media_context and bool(preferred)
        )

    def youtube_report(event, *args, **metadata):
        if event != "clarify_channel":
            report(event, *args, **metadata)
            return
        report_metadata(
            report,
            "error",
            youtube.CLARIFY_CHANNEL,
            youtube.CHANNEL_DETAIL,
            clarify_channel=local_backend() and voice is True and not _local_only and not screen_context,
        )

    def unresolved_report(answer, key=""):
        def callback(event, message, detail="", *, unresolved_navigation_declined=False, **metadata):
            if event == "error" and unresolved_navigation_declined:
                if speech_names.valid_key(key):
                    report_metadata(
                        report,
                        "error",
                        str(answer),
                        "Say “No, I meant …” with the correct app name.",
                        unknown_app_key=key,
                    )
                else:
                    report("error", str(answer))
            else:
                report_metadata(report, event, message, detail, **metadata)

        hosted_request(text, callback, unresolved_navigation=True)

    try:
        if dictation_text is not None:
            operation = (
                dictation.insert_guarded if reviewed_input_available(control) and not _local_only else dictation.insert
            )
            answer = input_call(control, operation, dictation_text)
            if answer == "Text inserted.":
                report("done", answer)
            else:
                report_metadata(
                    report,
                    "error",
                    "Could not insert dictated text.",
                    dictation_reason=dictation.reason(answer),
                )
            return
        if authority == "text":
            hosted_request(original, report, allow_conversation=True)
            return
        if (
            launch_kind in {"app", "verified"}
            and target not in local_actions.SITES
            and not _local_only
            and local_backend()
            and _glyph_configured()
        ):
            if not reviewed_input_available(control):
                report("error", "Visible app launch requires an active Freefall desktop session.")
            else:
                input_report_call(
                    control,
                    _visible_app_launch,
                    target,
                    report,
                    **({"recognize_spoken_app": True} if voice is True else {}),
                )
            return
        if _TAB_CLOSE_MENTION.search(text):
            from desktop_turn import browser_close_shortcut

            if not browser_close_shortcut(text) or _local_only or CORRECTION.match(original):
                report("error", "Say “close this tab” or “close all tabs in this window” as a separate command.")
            elif not reviewed_input(text, report, control):
                report("error", "Tab closing needs an active local Freefall session with reviewed gestures enabled.")
            return
        if dictation.focus_requested(text):
            label = dictation.focus_label(text)
            if (
                not label
                or len(command_parts(text)) != 1
                or UNSAFE_REQUEST.search(text)
                or not reviewed_input_available(control)
                or _local_only
                or screen_context
                or correction_key
                or previous_command
            ):
                report("error", "Focus a safe text field using its visible label in a single request.")
                return
            answer = input_call(control, dictation.focus_field, label)
            if answer == dictation.FOCUS_SUCCESS:
                report("done", answer)
            else:
                report("error", dictation.FOCUS_FAILURE)
            return
        if UNSAFE_REQUEST.search(text):
            report("error", "That action needs your direct control.")
            return
        if keyboard_request(text):
            if reviewed_input_available(control) and not _local_only:
                try:
                    from gestures import navigation_key
                except ModuleNotFoundError as exc:
                    if exc.name != "gestures":
                        raise
                else:
                    if navigation_key(text) and reviewed_input(text, report, control):
                        return
            report(
                "error",
                "Freefall can only send supported navigation shortcuts during a reviewed desktop session.",
                "To use other keyboard shortcuts, press the keys yourself.",
            )
            return
        if hold := _LONG_PRESS_REQUEST.match(text):
            if _HOLD_DURATION.search(text[hold.end() :]):
                report("error", "Freefall only supports a fixed reviewed long press.")
            elif _local_only or not reviewed_input(text, report, control):
                report("error", "A long press needs a reviewed desktop session.")
            return
        if local_actions.clean(text) in {"forget my voice corrections", "forget my corrections"}:
            import accent

            results = (command_learning.forget(), speech_names.forget(), accent.forget())
            if all(results):
                report("done", "Forgot your voice corrections.")
            else:
                report("error", "Could not forget all your voice corrections.")
            return
        if local_actions.clean(text) == "forget my app corrections":
            if speech_names.forget():
                report("done", "Forgot your app corrections.")
            else:
                report("error", "Could not forget your app corrections.")
            return
        correction = CORRECTION.fullmatch(text)
        if correction and speech_names.valid_key(correction_key):
            name = correction[1].strip(" .!?")
            name = re.sub(r"[, ]+please$", "", name, flags=re.I)
            name = re.sub(r"^(?:the )?| app$", "", name, flags=re.I)
            target = speech_names.target_for(name)
            if target:
                if _glyph_configured():
                    if voice is not True or _local_only or not reviewed_input_available(control):
                        report("error", "A visible app correction requires an active Freefall desktop session.")
                        return

                    def save_verified_app_correction(event, message, detail="", **metadata):
                        if event == "done" and message.startswith(("Opened ", "Focused ")):
                            learned = speech_names.remember(correction_key, target)
                            detail = (
                                "I'll remember that app correction."
                                if learned
                                else "Your app correction could not be saved."
                            )
                        report_metadata(report, event, message, detail, **metadata)

                    input_report_call(control, _visible_app_launch, target, save_verified_app_correction)
                    return
                answer = input_call(control, local_actions.launch_app, target)
                if not answer.startswith(("Opened ", "Focused ")):
                    report("error", answer)
                    return
                learned = speech_names.remember(correction_key, target)
                detail = "I'll remember that app correction." if learned else "Your app correction could not be saved."
                report_metadata(report, "done", str(answer), detail, player=getattr(answer, "player", ""))
                return
        replacement = command_learning.replacement(text)
        if replacement:
            before = command_learning.previous(previous_command) if voice is True else ""
            after = normalize_spoken(replacement)
            if (
                _local_only
                or not before
                or not command_learning.valid_target(after)
                or UNSAFE_REQUEST.search(after)
                or normalize_dictation(after) is not None
                or has_compound_dictation(after)
            ):
                report("error", "Say the corrected command separately.")
                return

            learnable = command_learning.can_correct(before, after)

            def corrected_report(event, message, detail="", **metadata):
                if event == "done":
                    confirmation = "Applied your correction."
                    if learnable:
                        learned = command_learning.remember(before, after)
                        confirmation = (
                            "I'll remember that voice correction."
                            if learned
                            else "Your voice correction could not be saved."
                        )
                    detail = " ".join(filter(None, (detail, confirmation)))
                report_metadata(report, event, message, detail, **metadata)

            dispatch(after, corrected_report, preferred=preferred, _local_only=True, control=control)
            return
        if CORRECTION_MARKER.match(text) or (
            speech_names.valid_key(correction_key) and re.match(r"^no[ ,:]+", text, re.I)
        ):
            report("error", "Say which application you want to open as a new command.")
            return
        if voice is True and not _local_only and command_learning.previous(text):
            recalled = command_learning.recall(text)
            if (
                recalled != text
                and command_learning.can_correct(text, recalled)
                and not UNSAFE_REQUEST.search(recalled)
                and normalize_dictation(recalled) is None
                and not has_compound_dictation(recalled)
            ):
                report("status", "Using your saved voice correction.")

                def recalled_report(event, message, detail="", **metadata):
                    if event == "done":
                        detail = " ".join(filter(None, (detail, "Used your saved voice correction.")))
                    report_metadata(report, event, message, detail, **metadata)

                dispatch(recalled, recalled_report, preferred=preferred, _local_only=True, control=control)
                return
        if answer := local_actions.time_or_date(text):
            report("done", answer)
            return
        # An annotation is a local visual aid. Its separate trusted event
        # channel carries no commands from the hosted planner.
        try:
            import ink
        except ModuleNotFoundError as exc:
            if exc.name != "ink":
                raise
        else:
            annotation_options = {}
            if reviewed_input_available(control) and not _local_only and not correction_key:
                # Ink calls the locator only for a named target whose trusted
                # accessibility scan found no match.
                def locate_visual(subject):
                    return visual_annotation_anchor(subject, report, control)

                annotation_options["locate_visual"] = locate_visual
            try:
                instruction = ink.prepare(text, **annotation_options)
                if instruction is None and control is not None:
                    prepare_point = getattr(ink, "prepare_point", None)
                    if prepare_point is not None:
                        instruction = prepare_point(text, **annotation_options)
            except ValueError as exc:
                report("error", str(exc))
                return
            if instruction is not None:
                report("ink", "", instruction=instruction)
                return
        if point.matches(text):
            report("status", "Finding the requested control.")
            answer = point.show(text) or "Could not highlight that control."
            report("done" if answer == "Highlighted the matching control." else "error", answer)
            return
        if local_backend() and _ORDERED_PRESS_CANDIDATE.match(text):
            hosted_request(text, report)
            return
        # A complete Calculator expression can contain "and". Evaluate its
        # standalone grammar before recognizing a sequence of desktop actions.
        calculator_control = control if calculator.CALCULATOR_PREFIX.match(local_actions.clean(text)) else None
        answer = input_call(calculator_control, calculator.calculate, text)
        if answer is not None:
            report("error" if LOCAL_FAILURE.search(answer) else "done", answer)
            return
        playlist_context = {"preferred": preferred}
        if _local_only:
            playlist_context["local_only"] = True
        playlist_control = control if control and playlists.intent(text, preferred) is not None else None
        if input_report_call(
            playlist_control, playlists.perform, text, media_report, hosted_request, **playlist_context
        ):
            return
        if preferred == "spotify" and local_actions.clean(text) in {
            "play something",
            "play some music",
            "put on some music",
            "play a song",
        }:
            if not input_report_call(control, spotify.perform, "play music on Spotify", spotify_report):
                report("error", "Could not start Spotify playback.")
            return
        if input_report_call(control, spotify.perform, text, spotify_report):
            return
        handoff = browser_handoff(text)
        if handoff is not None:
            browser, goal = handoff
            launched = input_call(control, local_actions.launch_app, browser)
            if not isinstance(launched, str) or not launched.startswith(("Opened ", "Focused ")):
                report("error", launched or "Could not open the browser.", "The video action was skipped.")
                return
            if not input_report_call(control, youtube.perform, goal, youtube_report, hosted_request):
                report("error", "Could not find the video in the current browser tab.")
            return
        youtube_control = (
            control
            if control and (youtube.player_view_request(text) is not None or youtube.intent(text) is not None)
            else None
        )
        if input_report_call(youtube_control, youtube.perform, text, youtube_report, hosted_request):
            return
        media_text = re.sub(r"[, ]+please[ .!?]*$", "", text, flags=re.I)
        if input_report_call(control, media.perform, media_text, media_report, preferred=preferred):
            return
        if sequence:
            hosted_request(text, report)
            return
        commands = compound_commands(text)
        if commands:
            execute_compound(commands, report, control=control)
            return
        from app_goal import split_goal

        if not local_actions.is_browser_search(text) and split_goal(text):
            hosted_request(text, report)
            return
        if commands is not None:
            execute_compound(commands, report, control=control)
            return
        answer = input_call(control, local_actions.perform, text)
        if answer is not None:
            if isinstance(answer, local_actions.MissingApp) and not _local_only:
                name = app_name(text)
                key = speech_names.key_for(name) if name and name == answer.name else ""
                if speech_names.valid_key(key):
                    target = speech_names.recall(key) or speech_names.target_for(name)
                    if target and target != name:
                        retried = input_call(control, local_actions.launch_app, target)
                        if retried.startswith(("Opened ", "Focused ")):
                            report_metadata(report, "done", str(retried), player=getattr(retried, "player", ""))
                            return
                        answer = retried
                    elif local_actions.valid_unresolved_navigation(text):
                        unresolved_report(answer, key)
                        return
                    if isinstance(answer, local_actions.MissingApp):
                        report_metadata(
                            report,
                            "error",
                            str(answer),
                            "Say “No, I meant …” with the correct app name.",
                            unknown_app_key=key,
                        )
                        return
                elif local_actions.valid_unresolved_navigation(text):
                    unresolved_report(answer)
                    return
            if (
                isinstance(answer, local_actions.MissingFocus)
                and not _local_only
                and local_actions.valid_unresolved_navigation(text)
            ):
                unresolved_report(answer)
                return
            if isinstance(answer, local_actions.PlaybackTarget):
                report_metadata(report, "done", str(answer), player=answer.player)
            else:
                report("error" if LOCAL_FAILURE.search(answer) else "done", answer)
            return
        # The reviewed route defers to an accessible control when it has
        # evidence of one. An attempted gesture is terminal, including a
        # gesture whose effect could not be independently confirmed.
        if not _local_only and reviewed_input(text, report, control):
            return
        if input_report_call(control, point.click, text, report):
            return
        if local_actions.is_browser_search(text):
            report("error", "Could not open your web search.")
            return
        navigation = re.fullmatch(r"(?:open|switch to|bring up|focus) (.+)", local_actions.clean(text))
        if navigation and (
            re.search(r"[/\\~]|\.[a-z0-9]+\b", navigation[1])
            or local_actions.NAVIGATION_RESTRICTED.search(navigation[1])
        ):
            report("error", "Could not verify the requested interface action.")
            return
    except InputInterrupted as exc:
        if dictation_text is not None:
            report_metadata(
                report,
                "error",
                "Could not insert dictated text.",
                interrupted=True,
                dictation_reason="cancelled",
            )
        else:
            report_metadata(report, "error", str(exc), interrupted=True)
        return
    except Exception:
        report("error", "Freefall couldn't complete that local command.", "Try saying it again.")
        return
    if voice is True and not _local_only and _needs_app_action_detail(text):
        report("error", "Say the full action, or say “Open” followed by the app name.")
        return
    hosted_request(text, report, allow_conversation=True)


def main():
    try:
        request = sys.stdin.readline(MAX_REQUEST + 1)
        if len(request) > MAX_REQUEST:
            raise ValueError
        request = json.loads(request)
        text = request["text"]
        preferred = request.get("preferred", "")
        screen_context = request.get("screen_context", False)
        correction_key = request.get("correction_key", "")
        voice = request.get("voice", False)
        typed_continuation = request.get("typed_continuation", False)
        previous_command = request.get("previous_command", "")
        personal = request.get("personal", False)
        input_gate = request.get("input_gate", False)
        if (
            (preferred != "" and not valid_player(preferred))
            or type(screen_context) is not bool
            or type(voice) is not bool
            or type(personal) is not bool
            or type(input_gate) is not bool
            or not isinstance(previous_command, str)
            or (
                previous_command
                and (
                    not voice
                    or command_learning.previous(previous_command) != previous_command
                    or not isinstance(text, str)
                    or not command_learning.replacement(normalize_spoken(text))
                )
            )
            or (correction_key != "" and not speech_names.valid_key(correction_key))
            or not _valid_typed_continuation(
                typed_continuation,
                voice=voice,
                personal=personal,
                correction_key=correction_key,
                previous_command=previous_command,
            )
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        emit("error", "Freefall received an invalid command.")
        return
    context = {"preferred": preferred, "screen_context": screen_context}
    if correction_key:
        context["correction_key"] = correction_key
    if voice:
        context["voice"] = voice
    if typed_continuation:
        context["typed_continuation"] = True
    if personal and local_backend():
        context["personal"] = True
    if previous_command:
        context["previous_command"] = previous_command
    if "point_ref" in request:
        point_ref = request["point_ref"]
        if (
            not input_gate
            or not grounded.matches(text)
            or not grounded.valid(point_ref)
            or not _grounded_context_is_clean(
                voice=voice,
                typed_continuation=typed_continuation,
                personal=personal,
                preferred=preferred,
                screen_context=screen_context,
                conversation=request.get("conversation"),
                correction_key=correction_key,
                previous_command=previous_command,
            )
        ):
            emit("error", grounded.FAILURE)
            return
        context["point_ref"] = point_ref
    if (
        (voice or typed_continuation)
        and "conversation" in request
        and not screen_context
        and not correction_key
        and not previous_command
    ):
        turn = clean_conversation(request["conversation"])
        if turn is not None:
            context["conversation"] = turn
    if __name__ == "__main__":
        context["control"] = InputGate(emit, sys.stdin, enabled=input_gate)
    dispatch(text, **context)


if __name__ == "__main__":
    main()
