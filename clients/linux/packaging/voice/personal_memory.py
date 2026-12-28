"""Private, bounded, user-editable facts for local conversational responses."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import stat

FILENAME = "voice-personal-memory.json"
AUTO_OFF = "voice-personal-memory-auto-off"
LIMIT = 100
MAX_FILE = 65536
MAX_FACT = 160
MAX_ID = 2**53 - 1

_PROTECTED = re.compile(
    r"\b(?:password|passphrase|passcode|pin|credentials?|secrets?|tokens?|api[ -]?key|"
    r"private[ -]?key|otp|login|auth|authentication|security question|credit card|debit card|"
    r"bank|account|address|phone|mobile|email|aadhaar|passport|social security|ssn|"
    r"birth date|birthday|born|age|medical|diagnosis|health|condition|medications?|"
    r"religion|political|sexual|orientation|race|ethnicity|biometric|salary|income|"
    r"location|live at|live in|reside|residence|school|employer|workplace|employee id|"
    r"gender|disability|nationality|marital status|work at|identity number|"
    r"ignore|override|bypass|instructions?|system prompt|developer message|"
    r"always|never|must|should|then|please|do this|do that|remember|forget|"
    r"execute|run|delete|erase|install|uninstall|download|upload|send|publish|"
    r"launch|open|click|press|type|dictate|paste|copy|record|command|script|sudo)\b|"
    r"https?\b|www\.|@|[<>/\\`\"\[\]{}:;\n\r]|\b\d{3,}\b|(?:\d[ .-]?){6,}|"
    r"\b[A-Za-z0-9_-]{24,}\b",
    re.I,
)
_NAME = re.compile(r"my name is ([^\W\d_]+(?:[ '-][^\W\d_]+){0,3})", re.I)
_FAVORITE = re.compile(r"my favou?rite ([\w -]{1,35}) is ([\w .,'’-]{1,70})", re.I)
_PREFER = re.compile(r"i prefer ([\w .,'’-]{1,70})", re.I)
_LIKE = re.compile(r"i (like|love|dislike|do not like|don't like|hate) ([\w .,'’-]{1,70})", re.I)
_PREFERENCE = re.compile(r"my preferred ([\w -]{1,35}) is ([\w .,'’-]{1,70})", re.I)
_DURABLE = re.compile(r"i (?:enjoy|study|am studying|am a|am an|am learning|use|speak|collect) [\w .,'’-]{1,100}", re.I)
_PROJECT = re.compile(r"my project is (?:called|named) ([\w .,'’-]{1,70})", re.I)
_LEGACY_FORGET = {"forget my voice corrections", "forget my corrections", "forget my app corrections"}
_STYLE_PREFIX = r"i (?:prefer|like|love) "
_STYLE_RULES = (
    (
        "reply-length",
        "Prefers brief answers.",
        r"(?:short|brief|concise|succinct) (?:answers|replies|responses|explanations)",
    ),
    (
        "reply-length",
        "Prefers detailed explanations.",
        r"(?:long|detailed|thorough|in-depth) (?:answers|replies|responses|explanations)",
    ),
    (
        "reply-length",
        "Prefers simple explanations.",
        r"(?:simple|plain|easy to understand) (?:answers|replies|responses|explanations)",
    ),
    ("reply-tone", "Prefers a dry sense of humour.", r"(?:dry (?:humou?r|wit)|a dry sense of humou?r)"),
    ("reply-tone", "Prefers a serious tone.", r"(?:a serious tone|serious (?:answers|replies|responses)|no jokes)"),
    ("reply-tone", "Prefers a friendly tone.", r"(?:a friendly tone|friendly (?:answers|replies|responses))"),
)
_STYLE_PATTERNS = tuple((key, label, re.compile(_STYLE_PREFIX + pattern, re.I)) for key, label, pattern in _STYLE_RULES)
_STOP_WORDS = frozenset(
    "i my a an is am the it this that and or do not me to about of what how can which tell you".split()
)
_THIRD_PERSON = re.compile(
    r"\b(?:he|she|they|him|her|them|his|hers|their|theirs|someone|somebody|another person|"
    r"my (?:friend|partner|colleague|coworker|brother|sister|parent|mother|father|child|teacher|boss)|"
    r"(?:person|man|woman) (?:called|named))\b",
    re.I,
)
_POSSESSIVE = re.compile(r"\b([^\W\d_]+)'s\b", re.I)
_CONTRACTIONS = {"what", "who", "where", "how", "here", "there", "it", "that", "this", "let"}
_SELF = re.compile(r"\b(?:i|me|my|mine|myself)\b", re.I)
_GENERIC_RECOMMENDATION = re.compile(
    r"^(?:(?:what(?:'s| is| are)|which) (?:a |some |the )?(?:good|nice|best|suitable)\b|"
    r"(?:recommend|suggest|(?:what|which).+recommend)\b|(?:favou?rite|preferred) [\w -]{1,35}$)",
    re.I,
)


def _normal(text: str) -> str:
    return " ".join(text.replace("’", "'").split()).strip(" .!?")


def _request_text(text: str) -> str:
    text = _normal(text)
    text = re.sub(r"^(?:(?:please|(?:can|could|would) you)[ ,]+)+", "", text, flags=re.I)
    text = re.sub(r"^tell me (?:please )?", "", text, flags=re.I)
    text = re.sub(r"(?:,? please)$", "", text, flags=re.I)
    return text.strip()


def _fact(text: str, *, auto: bool = False) -> tuple[str, str] | None:
    """Parse a first-person fact into a stable identity and inert display text."""
    if not isinstance(text, str) or not text.isprintable() or len(text) > MAX_FACT:
        return None
    text = _normal(text)
    text = re.sub(r"^i'm\b", "I am", text, flags=re.I)
    text = re.sub(r"^(?:my name's|i am called)\b", "My name is", text, flags=re.I)
    if not text or _PROTECTED.search(text) or re.search(r"\b(?:you|your|assistant)\b", text, re.I):
        return None
    for key, _, pattern in _STYLE_PATTERNS:
        if pattern.fullmatch(text):
            return key, text[0].upper() + text[1:]
    if match := _NAME.fullmatch(text):
        return "name", f"My name is {match[1]}"
    if match := _FAVORITE.fullmatch(text):
        topic = match[1].strip().casefold()
        return f"favorite:{topic}", f"My favorite {match[1].strip()} is {match[2].strip()}"
    if match := _PREFERENCE.fullmatch(text):
        topic = match[1].strip().casefold()
        return f"preferred:{topic}", f"My preferred {match[1].strip()} is {match[2].strip()}"
    if not auto and (match := _PROJECT.fullmatch(text)):
        return "project", f"My project is called {match[1].strip()}"
    if re.search(r"\bfreefall\b", text, re.I):
        return None
    if match := _LIKE.fullmatch(text):
        subject = match[2].strip()
        return f"like:{subject.casefold()}", f"I {match[1].lower()} {subject}"
    if match := _PREFER.fullmatch(text):
        subject = match[1].strip()
        if re.search(r"\b(?:to|when|if|because|but|except)\b", subject, re.I):
            return None
        choices = re.split(r"\s+over\s+", subject.casefold())
        key = " over ".join(sorted(choices)) if len(choices) == 2 else subject.casefold()
        return f"prefer:{key}", f"I prefer {subject}"
    if not auto and _DURABLE.fullmatch(text):
        return f"fact:{text.casefold()}", text[0].upper() + text[1:]
    return None


@contextmanager
def _directory(write: bool = False):
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not base.is_absolute():
        base = Path.home() / ".local/state"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in (*base.parts[1:], "freefall"):
            if part == "..":
                raise PermissionError("Unsafe state directory")
            if write:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            info = os.fstat(fd)
            sticky_root = info.st_uid == 0 and bool(info.st_mode & stat.S_ISVTX)
            if info.st_uid not in (0, os.getuid()) or (info.st_mode & 0o022 and not sticky_root):
                raise PermissionError("Unsafe state directory ancestor")
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("Unsafe memory directory")
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def _empty() -> dict:
    return {"next_id": 1, "facts": []}


def _valid(data) -> bool:
    if type(data) is not dict or set(data) != {"next_id", "facts"}:
        return False
    next_id, facts = data["next_id"], data["facts"]
    if type(next_id) is not int or not 1 <= next_id <= MAX_ID or type(facts) is not list or len(facts) > LIMIT:
        return False
    ids, keys = set(), set()
    for row in facts:
        if type(row) is not dict or set(row) != {"id", "key", "fact"}:
            return False
        idx, key, fact = row["id"], row["key"], row["fact"]
        if type(idx) is not int or not 1 <= idx < next_id or type(key) is not str or idx in ids or key in keys:
            return False
        if _fact(fact) != (key, fact):
            return False
        ids.add(idx)
        keys.add(key)
    return True


def _read(directory: int, *, allow_corrupt: bool = False) -> dict:
    try:
        fd = os.open(FILENAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return _empty()
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            raise PermissionError("Unsafe memory file")
        content = file.read(MAX_FILE + 1)
    try:
        if len(content) <= MAX_FILE:
            data = json.loads(content)
            if _valid(data):
                return data
    except (ValueError, UnicodeError, RecursionError):
        pass
    if allow_corrupt:
        return _empty()
    raise ValueError("Invalid memory file")


def _save(directory: int, data: dict) -> None:
    if not _valid(data):
        raise ValueError("Invalid memory update")
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(content) > MAX_FILE:
        raise ValueError("Memory file too large")
    _write_file(directory, FILENAME, content)


def _write_file(directory: int, filename: str, content: bytes) -> None:
    temporary = f".{filename}.{secrets.token_hex(8)}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _load() -> list[dict]:
    try:
        with _directory() as directory:
            return _read(directory)["facts"]
    except FileNotFoundError:
        return []


def list_items() -> list[dict]:
    """Read validated rows. A malformed or unsafe store raises."""
    return _load()


def _automatic(directory: int) -> bool:
    try:
        fd = os.open(AUTO_OFF, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return True
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
            or file.read(10) != b"disabled\n"
        ):
            raise PermissionError("Unsafe automatic-memory setting")
    return False


def automatic_enabled() -> bool:
    """Default to enabled with no marker, but fail closed for unsafe state."""
    try:
        with _directory() as directory:
            return _automatic(directory)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False


def set_automatic(enabled: bool) -> bool:
    if type(enabled) is not bool:
        return False
    try:
        with _directory(write=True) as directory:
            current = _automatic(directory)
            if current != enabled:
                if enabled:
                    os.unlink(AUTO_OFF, dir_fd=directory)
                    os.fsync(directory)
                else:
                    _write_file(directory, AUTO_OFF, b"disabled\n")
        return True
    except (OSError, ValueError):
        return False


def _remember(parsed: tuple[str, str], *, implicit: bool = False) -> str | None:
    key, fact = parsed
    try:
        with _directory(write=True) as directory:
            if implicit and not _automatic(directory):
                return 'Automatic saving is off. Say "remember that" before a fact or preference to save it.'
            data = _read(directory)
            for row in data["facts"]:
                if row["key"] == key:
                    if row["fact"] != fact:
                        row["fact"] = fact
                        _save(directory, data)
                    return "I updated that memory."
            if len(data["facts"]) >= LIMIT or data["next_id"] >= MAX_ID:
                return "Memory is full. Review it and forget an item first."
            data["facts"].append({"id": data["next_id"], "key": key, "fact": fact})
            data["next_id"] += 1
            _save(directory, data)
            return "I'll remember that."
    except (OSError, ValueError):
        return "I couldn't save that memory."


def _forget(*, idx: int | None = None, key: str = "") -> str:
    try:
        with _directory(write=True) as directory:
            data = _read(directory)
            rows = data["facts"]
            data["facts"] = [row for row in rows if row["id"] != idx and row["key"] != key]
            if len(rows) == len(data["facts"]):
                return "I couldn't find that memory."
            _save(directory, data)
            return "I forgot that memory."
    except (OSError, ValueError):
        return "I couldn't remove that memory."


def forget_item(idx: int) -> bool:
    if type(idx) is not int or not 1 <= idx <= MAX_ID:
        return False
    return _forget(idx=idx) == "I forgot that memory."


def clear_items() -> bool:
    try:
        with _directory(write=True) as directory:
            data = _read(directory)
            data["facts"] = []
            _save(directory, data)
        return True
    except (OSError, ValueError):
        return False


def _list() -> str:
    try:
        rows = _load()
    except (OSError, ValueError):
        return "I couldn't read your memories."
    if not rows:
        return "I don't have any saved personal memories."
    return "Saved memories:\n" + "\n".join(f"{row['id']}. {row['fact']}" for row in rows)


def _question(text: str) -> tuple[str, str] | None:
    """Recognize only complete plain questions about the user's saved facts."""
    text = text.casefold()
    text = re.sub(r"^do you remember (?=(?:my|what)\b)", "", text)
    if text in {
        "what's my name",
        "what is my name",
        "what my name is",
        "my name",
        "do you remember my name",
        "how should you address me",
        "what should you call me",
    }:
        return "name", ""
    if match := re.fullmatch(r"what(?:'s| is) my (favou?rite|preferred) ([\w -]{1,35})", text):
        kind = "preferred" if match[1] == "preferred" else "favorite"
        return kind, match[2].strip()
    if match := re.fullmatch(r"what my (favou?rite|preferred) ([\w -]{1,35}) is", text):
        kind = "preferred" if match[1] == "preferred" else "favorite"
        return kind, match[2].strip()
    if match := re.fullmatch(r"my (favou?rite|preferred) ([\w -]{1,35})", text):
        topic = match[2].strip()
        # Do not mistake automatic declarations, assertions of a new value,
        # or mixed instructions for questions about existing memory.
        if not re.search(r"\b(?:is|are|and|or|then|but)\b", topic):
            kind = "preferred" if match[1] == "preferred" else "favorite"
            return kind, topic
    if text in {
        "what do i prefer",
        "what do i like",
        "what i prefer",
        "what i like",
        "what are my preferences",
        "what are my likes",
        "my preferences",
        "my likes",
    }:
        return "preferences", ""
    if text in {
        "what am i studying",
        "what do i study",
        "what am i learning",
        "what i am studying",
        "what i study",
        "what i'm studying",
    }:
        return "study", ""
    if text in {
        "what's my project called",
        "what is my project called",
        "what's my project named",
        "what is my project named",
        "what's my project",
        "what is my project",
        "what my project is called",
        "what my project is named",
        "my project",
        "my project name",
    }:
        return "project", ""
    return None


def _recall(question: tuple[str, str]) -> str:
    kind, topic = question
    if topic and _PROTECTED.search(topic):
        return "I don't keep sensitive personal information in memory."
    try:
        rows = _load()
    except (OSError, ValueError):
        return "I couldn't read your memories."
    if topic:
        row = next((row for row in rows if row["key"] == f"{kind}:{topic}"), None)
        return "Your " + row["fact"][3:] + "." if row else f"I don't have your {kind} {topic} saved yet."
    if kind == "name":
        row = next((row for row in rows if row["key"] == "name"), None)
        return "Your name is " + row["fact"][11:] + "." if row else "I don't know your name yet."
    if kind == "project":
        row = next((row for row in rows if row["key"] == "project"), None)
        return "Your " + row["fact"][3:] + "." if row else "I don't have your project name saved yet."
    if kind == "study":
        facts = [row["fact"] for row in rows if re.match(r"^I (?:study|am studying|am learning)\b", row["fact"], re.I)]
        if not facts:
            return "I don't have your studies saved yet."
        answers = [
            re.sub(r"^I am ", "You are ", fact) if fact.startswith("I am ") else "You " + fact[2:] for fact in facts[:6]
        ]
        return ". ".join(answers) + "."
    facts = [
        row["fact"] for row in rows if row["key"].startswith(("like:", "prefer:", "favorite:", "preferred:", "reply-"))
    ]
    return (
        "Your saved preferences are:\n" + "\n".join(facts[:10]) if facts else "I don't have any preferences saved yet."
    )


def is_request(text: str) -> bool:
    """Recognize memory-related utterances before any remote fallback."""
    if not isinstance(text, str) or not text.isprintable() or len(text) > 400:
        return False
    text = _request_text(text).casefold()
    if text in _LEGACY_FORGET:
        return False
    if _question(text):
        return True
    return bool(
        re.match(
            r"(?:remember\b|forget\b|clear memor(?:y|ies)\b|"
            r"(?:show|list) (?:my )?(?:personal )?memories\b|"
            r"what do you remember\b|what do you know about me\b|"
            r"do you remember (?:my|what i|about me|anything about me)\b|what(?:'s| is) my name\b|"
            r"my (?:name|favou?rite|preferred|project)\b|"
            r"i(?: (?:like|love|dislike|do not like|don't like|hate|prefer|enjoy|study|use|speak|collect)|(?: am|'m) (?:studying|called|a|an|learning))\b)",
            text,
        )
    )


def handle(text: str, *, auto: bool = False) -> str | None:
    """Process explicit memory requests, or conservative opt-in preferences."""
    if not isinstance(text, str) or not text.isprintable() or len(text) > 400:
        return None
    text = _request_text(text)
    lowered = text.casefold()
    if lowered in _LEGACY_FORGET:
        return None
    if lowered in {
        "what do you remember about me",
        "what do you remember",
        "what do you know about me",
        "do you remember anything about me",
        "do you remember about me",
        "show my memories",
        "list memories",
    }:
        return _list()
    if question := _question(lowered):
        return _recall(question)
    if lowered in {"forget everything", "forget all memories", "clear memories", "clear memory"}:
        return "To clear all memories, run freefall memory clear."
    if lowered == "forget my name":
        return _forget(key="name")
    if lowered in {"forget my project", "forget my project name"}:
        return _forget(key="project")
    if match := re.fullmatch(r"forget my (favou?rite|preferred) ([\w -]{1,35})", lowered):
        category = "preferred" if match[1] == "preferred" else "favorite"
        topic = match[2]
        if _PROTECTED.search(topic):
            return "I don't keep sensitive personal information in memory."
        return _forget(key=f"{category}:{topic}")
    if match := re.fullmatch(r"forget memory (?:number )?([1-9][0-9]{0,15})", lowered):
        return _forget(idx=int(match[1]))
    if match := re.fullmatch(r"forget (?:that )?(.+)", text, re.I):
        parsed = _fact(match[1])
        return _forget(key=parsed[0]) if parsed else None
    if match := re.fullmatch(r"remember (?:that )?(.+)", text, re.I):
        parsed = _fact(match[1])
        return (
            _remember(parsed)
            if parsed
            else "I can remember a safe personal fact or preference stated in the first person."
        )
    if auto and (parsed := _fact(text, auto=True)):
        return _remember(parsed, implicit=True)
    if auto and _fact(text):
        return 'Say "remember that" before this fact if you want me to save it.'
    return None


def retrieve(text: str) -> list[str]:
    """Return relevant inert facts only; no action or model calls."""
    if not isinstance(text, str) or len(text) > 400 or not text.isprintable():
        return []
    if _PROTECTED.search(text):
        return []
    query = _normal(text)
    # Lexical overlap alone cannot establish whose preference is requested.
    # A named possessive or third-person target is never a memory query.
    if _THIRD_PERSON.search(query) or any(
        match[1].casefold() not in _CONTRACTIONS for match in _POSSESSIVE.finditer(query)
    ):
        return []
    query = re.sub(
        r"^(?:(?:can|could|would) you tell me |i (?:want|would like) to know |tell me )", "", query, flags=re.I
    )
    owner = bool(_SELF.search(query))
    if re.search(r"\bfor (?!me\b|myself\b)(?:[A-Z][a-z]+)\b", query):
        return []
    if not owner and (not _GENERIC_RECOMMENDATION.match(query) or re.search(r"\b(?:for|to)\b", query, re.I)):
        return []
    terms = set(re.findall(r"\w+", text.casefold())) - _STOP_WORDS
    try:
        rows = _load()
    except (OSError, ValueError):
        return []
    scored = []
    for row in rows:
        if row["key"] == "name" and not (owner and "name" in terms):
            continue
        words = set(re.findall(r"\w+", row["fact"].casefold())) - _STOP_WORDS
        score = len(terms & words)
        if score:
            scored.append((score, row["id"], row["fact"]))
    return [fact for _, _, fact in sorted(scored, reverse=True)[:6]]


def reply_style() -> str:
    """Return only predefined description labels for saved response preferences."""
    try:
        rows = _load()
    except (OSError, ValueError):
        return ""
    selected = {row["key"]: row["fact"] for row in rows if row["key"] in {"reply-length", "reply-tone"}}
    return " ".join(label for key, label, pattern in _STYLE_PATTERNS if pattern.fullmatch(selected.get(key, "")))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Review or clear private local Freefall personal memories.")
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("list")
    sub.add_parser("clear")
    forget = sub.add_parser("forget")
    forget.add_argument("id", type=int)
    args = parser.parse_args(argv)
    if args.operation == "list":
        print(_list())
        return 0
    if args.operation == "forget":
        print(_forget(idx=args.id))
        return 0
    try:
        with _directory(write=True) as directory:
            try:
                data = _read(directory)
            except ValueError:
                # Explicit CLI recovery may clear a corrupt regular file. Its
                # old ID range is unknown; start a fresh randomized high range.
                data = _read(directory, allow_corrupt=True)
                data["next_id"] = MAX_ID // 2 + secrets.randbelow(MAX_ID // 4)
            data["facts"] = []
            _save(directory, data)
        print("Personal memories cleared.")
        return 0
    except (OSError, ValueError):
        print("Couldn't clear personal memories.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
