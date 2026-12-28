"""Validation for a bounded local conversational follow-up."""

import re


_SENSITIVE = re.compile(
    r"\b(?:password|passphrase|passcode|pin|secret|credentials?|api[ -]?key|"
    r"access[ -]?token|bearer|private[ -]?key|otp|one[ -]?time (?:code|password)|"
    r"social security|aadhaar|credit card|debit card|bank account)\b|"
    r"(?<!\d)(?:\d[ .-]?){6,}\d(?!\d)|"
    r"\b(?:sk|ghp|github_pat|xox[baprs])[-_][A-Za-z0-9_-]{8,}\b|"
    r"\b[A-Za-z0-9_-]{24,}\b|\b[^\s@]+@[^\s@]+\.[A-Za-z]{2,}\b",
    re.I,
)
_DICTATION = re.compile(r"\b(?:type|dictate|insert(?: text)?|paste|write exactly|transcribe)\b", re.I)
_FOLLOWUP = re.compile(
    r"(?:why|why is that|how so|how come|what about that|what do you mean|"
    r"what does that mean|can you elaborate|elaborate(?: on that)?|"
    r"explain (?:that|it|this)(?: a bit more| in more detail| more simply)?|"
    r"make (?:that|it|your answer|the answer) (?:shorter|simpler|clearer|more detailed|more concise)|"
    r"(?:summarize|simplify|clarify) (?:that|it|your answer|the answer)|"
    r"say (?:that|it) again|repeat (?:that|it|your answer)|"
    r"(?:give me|provide) (?:an|another|one more) example|"
    r"in (?:one|a single|two) sentences?|(?:a bit |a little )?more detail(?: please)?|"
    r"(?:a bit |a little )?shorter|(?:a bit |a little )?simpler|tell me more(?: about that)?)",
    re.I,
)


def clean_turn(value) -> dict | None:
    """Keep only the short, printable, non-sensitive question and answer."""
    if type(value) is not dict or set(value) != {"question", "answer"}:
        return None
    for text in value.values():
        if (
            type(text) is not str
            or not 1 <= len(text) <= 400
            or not text.strip()
            or not text.isprintable()
            or _SENSITIVE.search(text)
            or _DICTATION.search(text)
        ):
            return None
    return dict(value)


def text_followup(text) -> bool:
    """Recognize conversational requests only when the entire input matches."""
    if type(text) is not str or len(text) > 400 or not text.isprintable():
        return False
    text = text.strip().rstrip(".!?").strip()
    text = re.sub(r"^(?:please|could you|would you|can you)\s+", "", text, flags=re.I)
    text = re.sub(r"(?:,? please)$", "", text, flags=re.I)
    return _FOLLOWUP.fullmatch(text) is not None
