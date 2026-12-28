"""Recognize a single app launch followed by literal draft text."""

import re
import unicodedata

_PREFIX = re.compile(r"^(?:(?:please|(?:can|could|would|will) you)[ ,]+){1,3}", re.I)
_DRAFT = re.compile(
    r"(?:open|launch) +(?P<app>[\w][\w .+-]{0,79}?)"
    r"(?: +| *, +)(?:and(?: +then)?|then) +(?:type|dictate)[,:]? (?P<literal>.+)",
    re.I,
)
_COMPOUND_APP = re.compile(r"\b(?:and|then|but|or|open|launch|start|switch|click|type|dictate|install|run)\b", re.I)
_RISKY_APP = re.compile(
    r"\b(?:shell|console|bash|zsh|command prompt|powershell|wallet|authenticator|"
    r"1 password|bit warden|keepass|seahorse|keychain|ssh|putty|pin entry)\b",
    re.I,
)
_DOMAIN = re.compile(r"(?:^| )(?:www\.|[a-z0-9-]+\.[a-z]{2,}(?:\.[a-z]{2,})*\b)", re.I)
_ACTION = (
    r"(?:open|launch|start|click|tap|press|enter|type|dictate|paste|insert|send|submit|"
    r"post|publish|delete|remove|wipe|buy|pay|transfer|install|close|save|run|execute|"
    r"move|drag|scroll|switch|select|focus|stop|cancel)"
)
_FOLLOWING_ACTION = re.compile(rf"(?:\b(?:and(?: +then)?|then) +|[,;.?!:—–-] +)(?:(?:please|now) +)*{_ACTION}\b", re.I)
_UNSAFE = re.compile(
    r"\b(?:sudo|chmod|chown|rm +-rf|mkfs|factory reset|(?:format|wipe) (?:the )?(?:disk|drive)|"
    r"delete (?:all|my)|send (?:the |a |an )?(?:email|message)|purchase|transfer money|"
    r"(?:enter|use) (?:my |the )?(?:password|passphrase|pin))\b",
    re.I,
)


def _match(text):
    if (
        not isinstance(text, str)
        or not 0 < len(text) <= 4096
        or any(unicodedata.category(char) in {"Cc", "Cf", "Cs", "Zl", "Zp"} for char in text)
    ):
        return None
    command = _PREFIX.sub("", text.lstrip(" "), count=1)
    return _DRAFT.fullmatch(command)


def matches_shape(text: str) -> bool:
    """Identify draft-shaped speech for literal preservation before authorization."""
    return _match(text) is not None


def parse(text: str) -> tuple[str, str] | None:
    """Return the app name and original draft payload for the guarded route."""
    match = _match(text)
    if match is None:
        return None
    from dictation import SECURE_APP, SECURE_VALUE
    from local_actions import launch_target
    from text_input import MAX_TEXT

    app, literal = match.group("app", "literal")
    if (
        _COMPOUND_APP.search(app)
        or _DOMAIN.search(app)
        or SECURE_APP.search(app)
        or SECURE_VALUE.search(app)
        or _RISKY_APP.search(app)
        or not literal.strip()
        or len(literal) > MAX_TEXT
        or not literal.isprintable()
        or _FOLLOWING_ACTION.search(literal)
        or _UNSAFE.search(literal)
    ):
        return None
    name = launch_target("open " + app)
    return (name, literal) if name else None
