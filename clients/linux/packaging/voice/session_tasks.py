"""Bounded, in-memory request history and queue for the voice coordinator."""

from collections import deque
from dataclasses import dataclass
import re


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
    r"(?:stop(?: (?:it|that|this(?: request| task)?|the (?:current )?(?:request|task)|what you(?:'re| are) doing))?"
    r"|cancel(?: (?:it|that(?: request| task)?|this(?: request| task)?|the (?:current )?(?:request|task)))?"
    r"|never ?mind|(?:don't|do not) (?:do|continue with) (?:it|that|this)"
    r"|(?:don't|do not) go ahead)(?: (?:right )?now)?"
)
_REPEATED_STOP = re.compile(r"stop(?:[\s,;.!?…—–-]+stop)+")
_WITHDRAW_PENDING = re.compile(
    r"(?:don't|do not) (?:click|press|select|choose|open|close|move|drag|scroll)"
    r"(?: on)? (?:it|this|that)(?: (?:one|button|link|tab|window|app|item|option))?"
)
_HOLD_CLAUSE = re.compile(r"(?:wait|hold on|hang on)(?: (?:a|one|for a|for one) (?:second|sec|moment|minute))?")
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


def interruption_control(text: str) -> str | None:
    """Recognize a complete cancellation or hold, with no command payload."""
    if not isinstance(text, str) or private_request(text):
        return None
    clause = " ".join(text.casefold().replace("’", "'").strip(_CLAUSE_MARKS).split())
    clause = _COURTESY_PREFIX.sub("", _COURTESY_SUFFIX.sub("", clause))
    if _HOLD_CLAUSE.fullmatch(clause):
        return "pause_tasks"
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
    return None


def redirect_text(text: str) -> str | None:
    """Recover a spoken replacement, or a context-dependent reference to clarify."""
    if not isinstance(text, str) or private_request(text):
        return None
    clause = _COURTESY_PREFIX.sub("", text.strip(_CLAUSE_MARKS))
    prefix = _REDIRECT_PREFIX.match(clause)
    if prefix:
        clause = _INTERRUPT_PREFIX.sub("", clause[prefix.end() :]).strip(_CLAUSE_MARKS)
    clause = _COURTESY_PREFIX.sub("", _COURTESY_SUFFIX.sub("", clause))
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
        if self.private:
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
