"""Learn bounded local command spellings after an explicit, successful correction."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import calculator
import media
import speech_names
import spotify

_FILENAME = "voice-command-corrections.json"
_LIMIT = 64
_MAX_BYTES = 16384
_SLOT = "#"
_NUMBER = re.compile(r"\b(?:\d{1,4}(?:\.\d{1,3})?)\b")
_NUMBER_WORD = re.compile(
    r"\b(?:" + "|".join((*calculator.SMALL, *calculator.TENS)) + r")(?: (?:" + "|".join(calculator.SMALL) + r"))?\b"
)
_BLOCKED = frozenset(
    (
        "no not never dont cannot wont cant shouldnt without but and then or "
        "stop cancel freefall wake quit close exit forget remember "
        "dictate dictation dictate write send message email mail password passcode "
        "secret token pin key login account address credentials private credit card "
        "delete erase remove install uninstall update download upload sudo root "
        "shutdown reboot restart terminal shell command run execute script "
        "open launch start switch focus search google click scroll press copy paste type "
        "microphone camera screenshot screen record url http https www"
    ).split()
)
_CORRECTION = re.compile(r"^(?:no[ ,]+)?i (?:said|meant)[ ,:]+(.+)$", re.IGNORECASE)
_LEVEL = r"(?:volume|brightness)"
_NUMBER_SLOT = re.escape(_SLOT)
_PERCENT = r"(?: percent|%)?"
_LEVEL_PATTERNS = (
    rf"(?:set |turn )?(?:the )?{_LEVEL} (?:to )?{_NUMBER_SLOT}{_PERCENT}",
    rf"(?:increase|raise|decrease|lower|turn up|turn down) (?:the )?{_LEVEL}(?: by {_NUMBER_SLOT}{_PERCENT})?",
    rf"(?:turn )?(?:the )?{_LEVEL} (?:up|down)(?: by {_NUMBER_SLOT}{_PERCENT})?",
)
_MATH = rf"(?:calculate|compute|solve|work out|what is|what's|how much is) {_NUMBER_SLOT} (?:plus|minus|times|multiplied by|divided by|over|[+*/-]) {_NUMBER_SLOT}"
_TIME = frozenset(
    (
        "what time is it",
        "what is the time",
        "tell me the time",
        "current time",
        "time",
        "what is the date",
        "what's the date",
        "what day is it",
        "what is today's date",
        "today's date",
        "date",
    )
)
_MUTE = r"(?:mute|unmute)(?: volume| sound| audio| speakers)?"
_PLAYLIST = r"(?:play|shuffle) (?:my )?(?:(?:liked songs|daily mix|discover weekly|release radar|favorites|favourites) )?playlist(?: on spotify)?"
_YEARLY_TITLE = rf"(?:{_NUMBER_SLOT} (?:your )?(?:top )?songs|your (?:top )?songs {_NUMBER_SLOT})"
_YEARLY = rf"play (?:the |my )?(?:{_YEARLY_TITLE} playlist|playlist (?:named |called )?{_YEARLY_TITLE})(?: on spotify)?"
# Compile shared correction grammar once as the action worker starts, before
# waiting for a spoken request. Every pattern retains its existing flags.
_TARGET_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        *_LEVEL_PATTERNS,
        _MATH,
        _MUTE,
        _PLAYLIST,
        _YEARLY,
        *(p for patterns in media.COMMANDS.values() for p in patterns),
        *(p for patterns in spotify.COMMANDS.values() for p in patterns if "open|launch|start" not in p),
    )
)
_ANCHORS = frozenset(
    (
        "set turn increase raise decrease lower percent brightness volume mute unmute time date "
        "what calculate compute solve how plus minus times divided over play playlist shuffle pause "
        "resume skip next previous song track video music audio it spotify"
    ).split()
)

# Transfer only semantically useful local vocabulary. Grammar words and named
# playlist content remain sentence-specific.
_TRANSFER_WORDS = _ANCHORS | {"sound", "speakers", "playback", "media", "continue", "last", "compute", "solve"}
_KNOWN_WORDS = (
    _TRANSFER_WORDS
    | frozenset(
        (
            "the my this that current on off up down to by is what what's today's "
            "a an me tell day again back go playing out how much it percent "
            "multiplied divided over spotify daily mix discover weekly release radar "
            "liked songs favorites favourites previous next play shuffle"
        ).split()
    )
    | frozenset(calculator.SMALL)
    | frozenset(calculator.TENS)
)
_WORD_PREFIX = "word:"
_CONFLICT = "word:!"
_STANDALONE = {"paws": "pause", "pores": "pause"}


def _word_key(word: str) -> str:
    return hashlib.sha256(("word\0" + word).encode("ascii")).hexdigest()


def _word_candidate(source: str, target: str) -> tuple[str, str] | None:
    differences = [(left, right) for left, right in zip(source.split(), target.split()) if left != right]
    if len(differences) != 1:
        return None
    left, right = differences[0]
    if right not in _TRANSFER_WORDS or left in _KNOWN_WORDS or not re.fullmatch(r"[a-z]{2,24}", left):
        return None
    return _word_key(left), _WORD_PREFIX + right


_PERCENT_SUFFIX = re.compile(r"(?<=\w)\s*%(?=$| )")
_PREVIOUS_TEXT = re.compile(r"[a-z0-9'%+*/. -]+")
_ALPHANUMERIC_OR_NEGATION = re.compile(r"[a-z]\d|\d[a-z]|\b(?:\w*'t)\b")
_LARGE_NUMBERS = re.compile(r"\d{4,}")
_RECENT_YEAR = re.compile(r"20\d{2}")
_WORDS = re.compile(r"[a-z]+")


def previous(text: str) -> str:
    """Normalize short safe utterances for the in-memory correction window."""
    if not isinstance(text, str) or len(text) > 100:
        return ""
    text = " ".join(text.strip().split()).lower().rstrip(" .?!")
    text = text.replace("’", "'").replace("‘", "'")
    # A written percent sign and its spoken form use the same number slot.
    text = _PERCENT_SUFFIX.sub(" percent", text)
    if not text or not _PREVIOUS_TEXT.fullmatch(text):
        return ""
    if len(text.split()) > 12 or _ALPHANUMERIC_OR_NEGATION.search(text):
        return ""
    large_numbers = _LARGE_NUMBERS.findall(text)
    if large_numbers and not (
        len(large_numbers) == 1
        and _RECENT_YEAR.fullmatch(large_numbers[0])
        and text.startswith("play ")
        and "playlist" in text.split()
    ):
        return ""
    if _BLOCKED.intersection(_WORDS.findall(text)):
        return ""
    if text not in _STANDALONE and not _ANCHORS.intersection(text.split()):
        return ""
    return text


def replacement(text: str) -> str:
    """Extract a complete, explicit correction; target checks are separate."""
    if not isinstance(text, str) or len(text) > 120:
        return ""
    match = _CORRECTION.fullmatch(text.strip())
    if not match:
        return ""
    return match[1].strip() if match[1].strip(" .?!") else ""


def _template(text: str) -> tuple[str, tuple[str, ...]]:
    # Match spoken numeric words separately. Numeric slots preserve their
    # original representation at recall time and their numeric meaning at opt-in.
    numbers = []
    matches = sorted((*_NUMBER.finditer(text), *_NUMBER_WORD.finditer(text)), key=lambda match: match.start())
    pieces = []
    end = 0
    for match in matches:
        pieces.extend((text[end : match.start()], _SLOT))
        numbers.append(match[0])
        end = match.end()
    pieces.append(text[end:])
    return "".join(pieces), tuple(numbers)


def _valid_template(value: str) -> bool:
    return (
        isinstance(value, str)
        and len(value) <= 100
        and (value in _TIME or any(pattern.fullmatch(value) for pattern in _TARGET_PATTERNS))
    )


def valid_target(text: str) -> bool:
    """Whether a complete explicitly spoken replacement is a bounded local intent."""
    value = previous(text)
    if not value:
        return False
    template, values = _template(value)
    if not _valid_template(template):
        return False
    if re.fullmatch(_YEARLY, template):
        return len(values) == 1 and _RECENT_YEAR.fullmatch(values[0]) is not None
    if re.fullmatch(_MATH, template):
        return calculator.split_expression(value) is not None
    if any(re.fullmatch(pattern, template) for pattern in _LEVEL_PATTERNS) and values:
        amount = calculator.number(values[0])
        if amount is None or amount != int(amount):
            return False
        if re.fullmatch(_LEVEL_PATTERNS[0], template):
            return (10 if "brightness" in value.split() else 0) <= amount <= 100
        return 1 <= amount <= 50
    return not values


def _tokens_match(source: str, target: str) -> bool:
    original, corrected = source.split(), target.split()
    if len(original) != len(corrected):
        return False
    changes = 0
    for left, right in zip(original, corrected):
        if left == right:
            continue
        if _SLOT in left + right:
            return False
        # Existing command verbs/subjects must retain their meaning; learning
        # is for mistranscription, not for replacing distinct valid commands.
        if left in _KNOWN_WORDS:
            return False
        changes += 1
    return 1 <= changes <= 2


def _safe_pair(before: str, after: str) -> tuple[str, str] | None:
    before, after = previous(before), previous(after)
    if not before or not after:
        return None
    if before in _STANDALONE and _STANDALONE[before] != after:
        return None
    source, original_values = _template(before)
    target, corrected_values = _template(after)
    if not valid_target(after) or _valid_template(source) or not _tokens_match(source, target):
        return None
    if len(original_values) != len(corrected_values) or any(
        calculator.number(left) != calculator.number(right) or calculator.number(left) is None
        for left, right in zip(original_values, corrected_values)
    ):
        return None
    return hashlib.sha256(source.encode("ascii")).hexdigest(), target


def can_correct(before: str, after: str) -> bool:
    return _safe_pair(before, after) is not None


def _read(directory: int) -> dict[str, str]:
    try:
        fd = os.open(_FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return {}
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise PermissionError("Unsafe correction state file")
        raw = file.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        return {}
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return {}
    if not isinstance(result, dict) or len(result) > _LIMIT:
        return {}
    if not all(
        speech_names.valid_key(key)
        and (
            _valid_template(value)
            or value == _CONFLICT
            or isinstance(value, str)
            and value.startswith(_WORD_PREFIX)
            and value[len(_WORD_PREFIX) :] in _TRANSFER_WORDS
        )
        for key, value in result.items()
    ):
        return {}
    return result


def remember(before: str, after: str) -> bool:
    pair = _safe_pair(before, after)
    if pair is None:
        return False
    key, target = pair
    try:
        with speech_names._directory(create=True) as directory:
            data = _read(directory)
            data.pop(key, None)
            data[key] = target
            source, _ = _template(previous(before))
            word = _word_candidate(source, target)
            if word is not None:
                word_key, word_value = word
                old = data.pop(word_key, None)
                data[word_key] = _CONFLICT if old is not None and old != word_value else word_value
            data = dict(list(data.items())[-_LIMIT:])
            temporary = f".{_FILENAME}.{secrets.token_hex(8)}"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w", encoding="ascii") as file:
                    os.fchmod(file.fileno(), 0o600)
                    json.dump(data, file, separators=(",", ":"))
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, _FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        return True
    except OSError:
        return False


def recall(text: str) -> str:
    value = previous(text)
    if not value:
        return text
    source, numbers = _template(value)
    if _valid_template(source):
        return text
    key = hashlib.sha256(source.encode("ascii")).hexdigest()
    try:
        with speech_names._directory() as directory:
            data = _read(directory)
            target = data.get(key, "")
    except OSError:
        return text
    if not _valid_template(target):
        # Try exactly one learned word in the new sentence. Every proposed
        # substitution must satisfy the same complete grammar and slot checks.
        candidates = set()
        words = source.split()
        for index, word in enumerate(words):
            if word in _KNOWN_WORDS or not re.fullmatch(r"[a-z]{2,24}", word):
                continue
            learned = data.get(_word_key(word), "")
            if not learned.startswith(_WORD_PREFIX) or learned == _CONFLICT:
                continue
            changed = words.copy()
            changed[index] = learned[len(_WORD_PREFIX) :]
            candidate = " ".join(changed)
            if _valid_template(candidate) and _tokens_match(source, candidate):
                candidates.add(candidate)
        if len(candidates) != 1:
            return text
        target = candidates.pop()
    if target.count(_SLOT) != len(numbers) or not _tokens_match(source, target):
        return text
    result = target
    for number in numbers:
        result = result.replace(_SLOT, number, 1)
    return result if _safe_pair(value, result) else text


def forget() -> bool:
    try:
        with speech_names._directory() as directory:
            os.unlink(_FILENAME, dir_fd=directory)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(0 if sys.argv[1:] == ["--forget"] and forget() else 1)
