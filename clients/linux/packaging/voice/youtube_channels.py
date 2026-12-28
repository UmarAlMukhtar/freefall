"""Conservative matching for spoken YouTube channel names."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from difflib import SequenceMatcher

_HANDLE = re.compile(r"@?([a-z0-9][a-z0-9._-]{1,28}[a-z0-9])", re.I | re.ASCII)
_WORDS = re.compile(r"[\w]+(?:['’-][\w]+)*", re.UNICODE)
_BAD = re.compile(
    r"\b(?:ignore|system prompt|instruction|execute|run|install|delete|send|password|secret|"
    r"credentials?|token|sudo|curl|wget|then|and then|followed by|click|press|play|open|launch|search|"
    r"forget|remember|stop|what is|tell me|my favou?rite|i am|i need|i want|how do|why is|can you)\b",
    re.I,
)


def safe_name(text: str) -> str:
    """Normalize only a bounded human-readable channel name or simple handle."""
    if not isinstance(text, str) or not 1 <= len(text) <= 96 or not text.isprintable():
        return ""
    # Validate explicit handles before any Unicode normalization or
    # punctuation trimming. A spoken title may end in punctuation, but
    # handle credentials must match the browser's exact path grammar.
    text = text.strip()
    if text.startswith("@"):
        return text.casefold() if _HANDLE.fullmatch(text) and not _BAD.search(text) else ""
    text = unicodedata.normalize("NFKC", text).casefold()
    if any(char in text for char in ":/\\\\<>;|&`$@={}[]()") or _BAD.search(text):
        return ""
    # Names may have spaces, punctuation and original apostrophes; no
    # arbitrary executable fragments, URLs or multiple requests.
    text = text.strip(" .,'’!?-")
    if re.search(r"\b(?:www\.|[a-z0-9-]+\.(?:com|org|net|io|dev|uk|in)\b)", text, re.I):
        return ""
    if not text or not all(char.isalnum() or char in " .,'’-!" for char in text):
        return ""
    words = _WORDS.findall(text)
    if not 1 <= len(words) <= 8 or not any(any(c.isalpha() for c in word) for word in words):
        return ""
    return " ".join(words)


def _skeletal(word: str) -> str:
    """Consonant skeleton, collapsing repeated sounds."""
    consonants = re.sub(r"[^a-z]", "", word)
    consonants = re.sub(r"[aeiouy]", "", consonants)
    return re.sub(r"(.)\1+", r"\1", consonants)


def _phonetic_sibling(left: str, right: str) -> bool:
    a, b = _skeletal(left), _skeletal(right)
    return len(a) >= 3 and a == b and min(len(left), len(right)) >= 4


def _similar(left: str, right: str) -> bool:
    # Orthographic similarity is additional evidence required to resolve;
    # a weaker phonetic sibling can only raise ambiguity.
    return _phonetic_sibling(left, right) and SequenceMatcher(None, left, right, autojunk=False).ratio() >= 0.55


def resolve(name: str, aliases: Mapping[str, str] | Iterable[tuple[str, str]]) -> str | None:
    """Resolve only exact or conservative uniquely supported candidates."""
    raw_handle = _HANDLE.fullmatch(name.strip()) if isinstance(name, str) else None
    exact_handle = raw_handle.group(1).casefold() if raw_handle else None
    name = safe_name(name)
    if not name:
        return None
    exact: dict[str, str] = {}
    approximate: dict[str, str] = {}
    phonetic_siblings: set[str] = set()
    wanted = name.split()
    items = aliases.items() if isinstance(aliases, Mapping) else aliases
    for alias, handle in items:
        key = safe_name(alias)
        canonical = _HANDLE.fullmatch(handle) if isinstance(handle, str) else None
        if not key or canonical is None:
            continue
        handle = canonical.group(1)
        folded = handle.casefold()
        if name == key or exact_handle == folded:
            exact.setdefault(folded, handle)
            continue
        words = key.split()
        if name.startswith("@") or key.startswith("@") or len(wanted) != len(words) or len(wanted) < 2:
            continue
        mismatches = [(left, right) for left, right in zip(wanted, words) if left != right]
        # At least one complete word must match, and a single phonetic
        # substitution is the only approximate step we infer.
        if len(mismatches) == 1 and _phonetic_sibling(*mismatches[0]):
            phonetic_siblings.add(folded)
            if _similar(*mismatches[0]):
                approximate.setdefault(folded, handle)
    if not exact and len(phonetic_siblings) != 1:
        return None
    candidates = exact or approximate
    return next(iter(candidates.values())) if len(candidates) == 1 else None
