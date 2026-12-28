"""Bounded, in-memory request history and queue for the voice coordinator."""

from collections import deque
from dataclasses import dataclass
import re

from local_actions import known_app, launch_target


_CORRECTION = re.compile(r"^(?:actually\b|correction\b|instead\b|i meant\b)", re.I)
_DICTATION_PREFIX = re.compile(
    r"^(?:(?:please|(?:can|could|would|will)\s+you|i\s+(?:want|need)\s+you\s+to|actually|okay|ok|alright|all right|"
    r"now|well|so|just|hey|i(?:['’]d| would)\s+(?:like|love)\s+(?:(?:for\s+)?you\s+to|to\s+have\s+you))"
    r"[\s,:;.!?…—–-]+)+",
    re.I,
)
_DICTATION_IMPERATIVE = re.compile(r"^(?:type|dictate|insert\s+text|enter\s+this\s+text)(?=$|[^\w])", re.I)
_DICTATION_COURTESY = re.compile(r"^mind\s+(?:(?:just|please)\s+)?(typing|dictating|inserting\s+text)(?=$|[^\w])", re.I)
_DICTATION_SEPARATOR = re.compile(r"[,;:…—–]|[.!?](?=\s)|\b(?:and|then|before|after|i\s+(?:meant|said))\b", re.I)
_UNSUPPORTED_LITERAL = re.compile(r"^[“\"‘']*(?:paste\b|write\s+(?:exactly|this\s+text)\b)", re.I)
_ACTION_LEAD = re.compile(r"^(?:open|launch|start|switch|focus|bring|click|press|scroll|move|drag)\b", re.I)
_DRAFT_PREVIEW_OPEN = re.compile(r"^(?:open|launch)\b", re.I)
_DRAFT_PREVIEW_BOUNDARY = re.compile(r"\b(?:and|then)\b|[,;.!?…—–]", re.I)
_PURPOSE_SEPARATOR = re.compile(r"\bto\b", re.I)
_QUALIFIED_WRITE = re.compile(
    r"\b(?:write|paste|enter)\b.+\b(?:in|into)\s+(?:(?:this|that|the|current|focused|active)\s+)*"
    r"(?:field|input|textbox|text box|editor|form)\b",
    re.I,
)
_PRIVATE_WORD = re.compile(
    r"\b(?:passwords?|passphrases?|pins?|secrets?|credentials?|tokens?|"
    r"type|typing|dictat(?:e|es|ed|ing|ion)|insert(?:ing)?\s+text|enter\s+this\s+text)\b",
    re.I,
)
_DICTATION_VERBS = {"typing": "type", "dictating": "dictate", "inserting text": "insert text"}
_CLAUSE_MARKS = " \t\r\n,.:;!?…—–-"
_INTERRUPT_PREFIX = re.compile(r"^(?:(?:no|wait|hold on|hang on|sorry|okay|ok|actually|uh|um)[\s,:;.!?…—–-]+)+", re.I)
_COURTESY_PREFIX = re.compile(r"^(?:(?:please|(?:can|could|would|will) you)[\s,]+)+", re.I)
_COURTESY_SUFFIX = re.compile(r"(?:[\s,;]+(?:please|thanks|thank you))+$", re.I)
_CANCEL_CLAUSE = re.compile(
    r"(?:stop(?: (?:it|that|doing that|this(?: request| task| action)?|the (?:current )?(?:request|task|action)"
    r"|what you(?:'re| are) doing))?"
    r"|cancel(?: (?:it|that(?: request| task| action)?|this(?: request| task| action)?"
    r"|the (?:current )?(?:request|task|action)))?"
    r"|never ?mind|(?:don't|do not) (?:do|continue with) (?:it|that|this)"
    r"|(?:don't|do not) go ahead)(?: (?:right )?now)?"
)
_REPEATED_STOP = re.compile(r"stop(?:[\s,;.!?…—–-]+stop)+")
_WITHDRAW_PENDING = re.compile(
    r"(?:don't|do not) (?:click|press|select|choose|open|close|move|drag|scroll)"
    r"(?: on)? (?:it|this|that)(?: (?:one|button|link|tab|window|app|item|option))?"
)
_HOLD_CLAUSE = re.compile(r"(?:wait|hold on|hang on)(?: (?:a|one|for a|for one) (?:second|sec|moment|minute))?")
_LAUNCH_INTERRUPTION = re.compile(
    r"^(?:stop (?:opening|launching)|cancel (?:the |this |that )?(?:opening|launching)(?: of)?)"
    r"\s+(?P<app>.+)$",
    re.I,
)
_LAUNCH_WITHDRAWAL = re.compile(r"^(?:don't|do not) (?:open|launch)\s+(?P<app>.+)$", re.I)
_LAUNCH_CANCEL = re.compile(r"^(?:stop|cancel) (?:the|this|that) (?:app )?launch$", re.I)
_CANCELLED_LAUNCH = re.compile(
    r"^cancell?ed (?:the |this |that )?(?:opening|launching)(?: of)?\s+(?P<app>.+)$",
    re.I,
)
_TARGET_NOUN = r"(?:one|app(?:lication)?|tab|link|target|control|button|window|item|option|choice|gesture)"
_WRONG_TARGET = re.compile(rf"^(?:(?:that|this|it)(?:'s| is| was) )?(?:the )?wrong {_TARGET_NOUN}$", re.I)
_REJECTED_TARGET = re.compile(rf"^not (?:this|that)(?: {_TARGET_NOUN})?$", re.I)
_WRONG_TARGET_REPAIR = re.compile(r"^(?:no|wait|hold on|hang on)[\s,:;.!?…—–-]+", re.I)
_UNCERTAIN_TARGET = re.compile(r"^(?:maybe|perhaps|i think|i'm not sure) (.+)$", re.I)
_LAUNCH_PLACEHOLDER = re.compile(
    r"(?:(?:the|this|that|my|your|an?) )?app(?:lication)?|(?:it|this|that)(?: one)?",
    re.I,
)
_LAUNCH_REPAIR_PREFIX = re.compile(
    r"^(?:(?:stop|cancel|never mind)(?:\s*[,;:.!…—–-]+\s*|\s+(?:and\s+)?(?="
    r"(?:stop|cancel|don't|do not|not this|not that|wrong|the wrong|that's|that is|that was|this is|"
    r"it's|it is|maybe|perhaps|i think)\b)))+",
    re.I,
)
_STOP_SENTENCE = re.compile(r"^stop\s*[,;:.!…—–-]+\s+(.+)$", re.I)
_STOP_DEICTIC_TAIL = re.compile(r"^(?:this|that|not) (\S.*)$", re.I)
_THEN_CLAUSE = re.compile(r"^(?:and )?then ", re.I)
_MEDIA_STOP_TAIL = re.compile(
    r"^(?:(?:the|my|your|this|that|current|all)\s+){0,3}"
    r"(?:play(?:ing|back)?|pause|music|spotify|song|track|podcast|video|audio|media)\b",
    re.I,
)
_EXPLICIT_LAUNCH_CORRECTION = re.compile(r"^i meant\s+(?P<launch>(?:open|launch)\s+.+)$", re.I)
_REDIRECT_PREFIX = re.compile(r"^(?:no|wait|hold on|hang on|actually)[\s,:;.!?…—–-]+", re.I)
_REPLACEMENT_ACTION = re.compile(
    r"^(?:open|launch|start|switch|focus|bring|click|press|select|choose|scroll|move|drag|"
    r"point|highlight|circle|show|go|play|resume|search|draw)\s+\S",
    re.I,
)
_AMBIGUOUS_REDIRECT = re.compile(
    r"(?:(?:the )?(?:other|different) (?:one|item|option)|the (?:first|second|third|next|previous) one"
    r"|(?:this|that) one|something (?:else|different))",
    re.I,
)
_UNBOUND_ACTION = re.compile(
    r"^(?:click|press|select|choose|open|show|play|highlight)(?: on)? "
    r"(?:(?:the )?(?:other|different) (?:one|item|option)|(?:this|that) one|something else)$",
    re.I,
)
_INSTEAD_SUFFIX = re.compile(r"[\s,]+instead$", re.I)
_MIXED_REDIRECT = re.compile(r"(?:\b(?:and|or|then)[\s,]+|[,;][\s,]*)(?:don't|do not|not|maybe|perhaps)\b", re.I)
_NEGATED_REDIRECT = re.compile(r"^(?:don't|do not)\b.*(?:[,;]|\b(?:but|instead)\b)", re.I)
_UNCLEAR_WITHDRAWAL = re.compile(
    r"(?:not (?:this|that) one"
    r"|(?:don't|do not) (?:click|press|select|choose|open|close|move|drag|scroll)(?:\s+.+\s+yet)?)",
    re.I,
)


def dictation_leadin(text: str) -> tuple[str, str] | None:
    """Return the command verb and untouched text after it."""
    if not isinstance(text, str):
        return None
    command = text.lstrip()
    prefix = _DICTATION_PREFIX.match(command)
    if prefix:
        command = command[prefix.end() :]
    if match := _DICTATION_IMPERATIVE.match(command):
        verb = " ".join(match[0].casefold().split())
        if verb == "enter this text":
            verb = "insert text"
        return verb, command[match.end() :]
    if prefix and (match := _DICTATION_COURTESY.match(command)):
        verb = _DICTATION_VERBS[" ".join(match[1].casefold().split())]
        return verb, command[match.end() :]
    return None


def _literal_clause(text: str) -> bool:
    lead = text.lstrip(" \t“\"‘'")
    command = _DICTATION_PREFIX.sub("", lead, count=1)
    return dictation_leadin(lead) is not None or _UNSUPPORTED_LITERAL.match(command) is not None


def contains_dictation_request(text: str) -> bool:
    """Identify direct or combined requests that may carry a literal payload."""
    if not isinstance(text, str):
        return False
    if _literal_clause(text) or _QUALIFIED_WRITE.search(text):
        return True
    if any(_literal_clause(text[match.end() :]) for match in _DICTATION_SEPARATOR.finditer(text)):
        return True
    command = _DICTATION_PREFIX.sub("", text.lstrip(), count=1)
    return _ACTION_LEAD.match(command) is not None and any(
        _literal_clause(command[match.end() :]) for match in _PURPOSE_SEPARATOR.finditer(command)
    )


def private_request(text: str) -> bool:
    """Conservatively redact dictation or credential content from visible task state."""
    return isinstance(text, str) and (_PRIVATE_WORD.search(text) is not None or contains_dictation_request(text))


def private_preview(text: str) -> bool:
    """Hide an opening command once an unfinished second clause could be dictation."""
    if not isinstance(text, str):
        return False
    if private_request(text):
        return True
    command = _DICTATION_PREFIX.sub("", text.lstrip(), count=1)
    return _DRAFT_PREVIEW_OPEN.match(command) is not None and _DRAFT_PREVIEW_BOUNDARY.search(command) is not None


def provisional_draft(text: str) -> bool:
    """Recognize a launch and an explicit draft verb in a partial transcript."""
    if not isinstance(text, str):
        return False
    command = _DICTATION_PREFIX.sub("", text.lstrip(), count=1)
    if _DRAFT_PREVIEW_OPEN.match(command) is None:
        return False
    return any(
        dictation_leadin(command[match.end() :]) is not None for match in _DRAFT_PREVIEW_BOUNDARY.finditer(command)
    )


def launch_interruption(text: str) -> bool:
    """Recognize a cancellation of an app opening or of the wrong desktop target."""
    if not isinstance(text, str) or private_request(text):
        return False
    original = text.strip().replace("’", "'")
    polite = _COURTESY_PREFIX.match(original)
    if original.endswith("?") and polite is None:
        return False
    clause = original[polite.end() :] if polite else original
    clause = _COURTESY_SUFFIX.sub("", clause.strip(_CLAUSE_MARKS))
    target_repair = _WRONG_TARGET_REPAIR.match(clause)
    clause = _INTERRUPT_PREFIX.sub("", clause)
    repair = _LAUNCH_REPAIR_PREFIX.match(clause)
    if repair:
        clause = _COURTESY_PREFIX.sub("", clause[repair.end() :])
    if _LAUNCH_CANCEL.fullmatch(clause):
        return True
    if repair and _REJECTED_TARGET.fullmatch(clause):
        return True
    if (repair or target_repair) and (
        _WRONG_TARGET.fullmatch(clause) or _WITHDRAW_PENDING.fullmatch(clause.casefold())
    ):
        return True
    match = _LAUNCH_INTERRUPTION.fullmatch(clause) or _LAUNCH_WITHDRAWAL.fullmatch(clause)
    if not match:
        return False
    app = " ".join(match["app"].split())
    return _LAUNCH_PLACEHOLDER.fullmatch(app) is not None or launch_target("open " + app) is not None


def cancelled_launch_report(text: str) -> bool:
    """Recognize a subjectless report about an app launch in progress."""
    if not isinstance(text, str) or private_request(text) or text.rstrip().endswith("?"):
        return False
    report = _CANCELLED_LAUNCH.fullmatch(text.strip(_CLAUSE_MARKS))
    if report is None:
        return False
    app = " ".join(report["app"].split())
    return _LAUNCH_PLACEHOLDER.fullmatch(app) is not None or launch_target("open " + app) is not None


def interruption_control(text: str) -> str | None:
    """Recognize a complete cancellation or hold, with no command payload."""
    if not isinstance(text, str) or private_request(text):
        return None
    if launch_interruption(text):
        return "stop"
    clause = " ".join(text.casefold().replace("’", "'").strip(_CLAUSE_MARKS).split())
    clause = _COURTESY_PREFIX.sub("", _COURTESY_SUFFIX.sub("", clause))
    repair = _WRONG_TARGET_REPAIR.match(clause) or _LAUNCH_REPAIR_PREFIX.match(clause)
    if repair:
        uncertain = _UNCERTAIN_TARGET.fullmatch(clause[repair.end() :])
        if uncertain and _WRONG_TARGET.fullmatch(uncertain[1]):
            return "pause_tasks"
    if _HOLD_CLAUSE.fullmatch(clause):
        return "pause_tasks"
    parts = re.split(r"[,;.!?…—–-]+\s*", clause)
    if len(parts) > 1 and all(_CANCEL_CLAUSE.fullmatch(part.strip()) for part in parts):
        return "stop"
    whole = _INTERRUPT_PREFIX.sub("", clause)
    if not whole and any(_HOLD_CLAUSE.fullmatch(part.strip()) for part in re.split(r"[,;.!?…—–-]+", clause)):
        return "pause_tasks"
    clause = _COURTESY_PREFIX.sub("", whole)
    if _CANCEL_CLAUSE.fullmatch(clause) or _REPEATED_STOP.fullmatch(clause):
        return "stop"
    if _WITHDRAW_PENDING.fullmatch(clause):
        return "stop"
    if _HOLD_CLAUSE.fullmatch(clause):
        return "pause_tasks"
    if "?" not in text and (separate_stop := _STOP_SENTENCE.fullmatch(clause)):
        tail = separate_stop[1]
        if _CANCEL_CLAUSE.fullmatch(f"stop {tail}"):
            return "stop"
        if _sequenced_stop_tail(tail):
            return None
        if tail != "listening" and not _MEDIA_STOP_TAIL.match(tail):
            return "pause_tasks"
    return None


def _sequenced_stop_tail(tail: str) -> bool:
    marker = _THEN_CLAUSE.match(tail)
    return marker is not None and _REPLACEMENT_ACTION.match(tail[marker.end() :]) is not None


def pending_stop_hold(text: str, *, spoken: bool) -> bool:
    """Recognize an unclear stop or stop sequence while desktop work is pending."""
    if not isinstance(text, str) or "?" in text or private_request(text):
        return False
    clause = " ".join(text.casefold().replace("’", "'").strip(_CLAUSE_MARKS).split())
    clause = _COURTESY_PREFIX.sub("", _COURTESY_SUFFIX.sub("", clause))
    clause = _COURTESY_PREFIX.sub("", _INTERRUPT_PREFIX.sub("", clause))
    separate = _STOP_SENTENCE.fullmatch(clause)
    if separate is not None:
        tail = separate[1]
    elif clause.startswith("stop "):
        tail = clause.removeprefix("stop ")
    else:
        return False
    if _sequenced_stop_tail(tail):
        return True
    if not spoken or not (target := _STOP_DEICTIC_TAIL.fullmatch(tail)):
        return False
    label = target[1]
    if _MEDIA_STOP_TAIL.match(label) or label == "listening":
        return False
    app = launch_target("open " + label)
    return app is None or not known_app(app)


def redirect_text(text: str) -> str | None:
    """Recover a spoken replacement, or a context-dependent reference to clarify."""
    if not isinstance(text, str) or private_request(text):
        return None
    clause = _COURTESY_PREFIX.sub("", text.strip(_CLAUSE_MARKS))
    prefix = _REDIRECT_PREFIX.match(clause)
    if prefix:
        clause = _INTERRUPT_PREFIX.sub("", clause[prefix.end() :]).strip(_CLAUSE_MARKS)
    clause = _COURTESY_PREFIX.sub("", _COURTESY_SUFFIX.sub("", clause))
    if explicit_launch := _EXPLICIT_LAUNCH_CORRECTION.fullmatch(clause):
        launch = explicit_launch["launch"]
        return launch if launch_target(launch) is not None else None
    if not clause or _CORRECTION.match(clause):
        return None
    instead = _INSTEAD_SUFFIX.search(clause)
    legacy_actual = prefix and prefix[0].strip(_CLAUSE_MARKS).casefold() == "actually"
    if instead is None and (not prefix or legacy_actual):
        return None
    replacement = clause[: instead.start()].rstrip(_CLAUSE_MARKS) if instead else clause
    if _AMBIGUOUS_REDIRECT.fullmatch(replacement) or _UNBOUND_ACTION.fullmatch(replacement):
        return ""
    normalized = replacement.replace("’", "'")
    if prefix and _UNCLEAR_WITHDRAWAL.fullmatch(normalized):
        return ""
    if _NEGATED_REDIRECT.match(normalized):
        return ""
    if _REPLACEMENT_ACTION.match(replacement):
        return "" if _MIXED_REDIRECT.search(normalized) else replacement
    return None


@dataclass(frozen=True)
class Request:
    text: str
    typed: bool
    followup: bool
    speaker: str | None
    private: bool
    previous: str = ""

    @property
    def label(self) -> str:
        if self.private or private_request(self.text):
            return "Private request"
        return " ".join(self.text.split())[:48]

    @property
    def correction(self) -> bool:
        if self.private or private_request(self.text):
            return False
        clause = _INTERRUPT_PREFIX.sub("", self.text.strip())
        return bool(_CORRECTION.match(self.text) or _CORRECTION.match(clause)) or redirect_text(self.text) is not None


class SessionTasks:
    def __init__(self, *, capacity: int = 5, history_limit: int = 3):
        self.capacity = capacity
        self.active: Request | None = None
        self.queued: deque[Request] = deque()
        self.recent: deque[str] = deque(maxlen=history_limit)
        self.paused = False
        self.hidden = False

    def enqueue(self, request: Request, *, first: bool = False) -> bool:
        if len(self.queued) >= self.capacity:
            return False
        if first:
            self.queued.appendleft(request)
        else:
            self.queued.append(request)
        return True

    def replace_last(self, request: Request) -> bool:
        if not self.queued or self.queued[-1].speaker != request.speaker:
            return False
        self.queued[-1] = request
        return True

    def finish(self, outcome: str):
        if self.active is not None:
            self.recent.appendleft(f"{outcome} · {self.active.label}")
            self.active = None

    def reset(self):
        self.active = None
        self.queued.clear()
        self.recent.clear()
        self.paused = False
        self.hidden = False

    def view(self) -> tuple[str, list[str], list[str], bool]:
        if self.hidden:
            return "", [], [], self.paused
        return (
            self.active.label if self.active else "",
            [request.label for request in self.queued],
            list(self.recent),
            self.paused,
        )
