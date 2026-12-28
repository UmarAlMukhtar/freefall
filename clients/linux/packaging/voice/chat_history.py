"""Bounded local conversation history with explicit historical retrieval."""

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
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from conversation import clean_turn, text_followup

FILENAME = "voice-chat-history.json"
OPT_OUT = "voice-chat-history-disabled"
LIMIT = 200
MAX_ID = 2**53 - 1
MAX_FILE = 1024 * 1024
_STOP_WORDS = frozenset(
    "a an the i my me you your we our us it its that this those these then did do does "
    "what when where which whom whose how why is are was were be been have has had "
    "about of and or to in on with for as can could would should please tell show "
    "search conversation conversations history discuss discussed talk talked say said "
    "last earlier previously previous yesterday before recent remember recall".split()
)
_SENSITIVE = re.compile(
    r"\b(?:login|authentication|authorization|account number|phone(?: number)?|mobile number|"
    r"passport|address|birthday|date of birth|social security|aadhaar|medical records?|"
    r"diagnosis|salary|income|biometric|credit card|debit card|bank account|"
    r"personal data|private information|private messages?)\b|"
    r"https?://|\bwww\.|\b(?:\d[ .()-]?){7,}\d?\b|"
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
    re.I,
)
_HISTORY_SEARCH = re.compile(
    r"(?:search (?:my|our) conversations for|what did we (?:discuss|talk) about)\s+(.+)",
    re.I,
)
_LAST = re.compile(r"what was our last conversation|what did we (?:discuss|talk) about last time", re.I)
_PAST = re.compile(
    r"\b(?:earlier|previously|previous discussion|last time|our last conversation|we discussed|we talked about)\b", re.I
)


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
                raise PermissionError("Unsafe history directory")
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
                raise PermissionError("Unsafe history directory ancestor")
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise PermissionError("Unsafe history directory")
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)


def _empty() -> dict:
    return {"next_id": 1, "turns": []}


def _clean_text(text: str) -> bool:
    return clean_turn({"question": text, "answer": text}) is not None and _SENSITIVE.search(text) is None


def _normal(text: str) -> str:
    return " ".join(text.split()).rstrip(" .!?")


def _request(text: str) -> tuple[str, str] | None:
    if not isinstance(text, str) or len(text) > 400 or not text.isprintable():
        return None
    text = _normal(text)
    text = re.sub(r"^(?:please|could you|would you|can you)\s+", "", text, flags=re.I)
    if _LAST.fullmatch(text):
        return "last", ""
    if match := _HISTORY_SEARCH.fullmatch(text):
        return "search", match[1].strip()
    return None


def is_request(text: str) -> bool:
    """Identify an explicit historical lookup without accessing the history."""
    return _request(text) is not None


def _clean(question: str, answer: str) -> dict | None:
    turn = clean_turn({"question": question, "answer": answer})
    if turn is None or not _clean_text(question) or not _clean_text(answer):
        return None
    if is_request(question) or _PAST.search(question) or text_followup(question):
        # History- and memory-dependent replies can duplicate old records and
        # resurrect a deleted turn. Short deictic follow-ups have no useful
        # standalone searchable topic.
        return None
    if re.search(r"\b(?:remember|forget|memory|memories|favorite|prefer|my name)\b", question, re.I):
        return None
    return turn


def _valid(data) -> bool:
    if type(data) is not dict or set(data) != {"next_id", "turns"}:
        return False
    next_id, turns = data["next_id"], data["turns"]
    if type(next_id) is not int or not 1 <= next_id <= MAX_ID or type(turns) is not list or len(turns) > LIMIT:
        return False
    previous_id = 0
    for row in turns:
        if type(row) is not dict or set(row) != {"id", "question", "answer"}:
            return False
        idx = row["id"]
        if type(idx) is not int or not previous_id < idx < next_id or _clean(row["question"], row["answer"]) is None:
            return False
        previous_id = idx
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
            raise PermissionError("Unsafe history file")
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
    raise ValueError("Invalid history file")


def _save(directory: int, data: dict) -> None:
    if not _valid(data):
        raise ValueError("Invalid history update")
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(content) > MAX_FILE:
        raise ValueError("History file too large")
    temporary = f".{FILENAME}.{secrets.token_hex(8)}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as file:
            os.fchmod(file.fileno(), 0o600)
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, FILENAME, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _load() -> list[dict]:
    try:
        with _directory() as directory:
            return _read(directory)["turns"]
    except FileNotFoundError:
        return []


def _automatic(directory: int) -> bool:
    try:
        info = os.stat(OPT_OUT, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return True
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
        or info.st_size != 0
    ):
        raise PermissionError("Unsafe automatic history setting")
    return False


def automatic_enabled() -> bool:
    """Default to saving eligible ordinary local turns, fail closed on unsafe state."""
    try:
        with _directory() as directory:
            return _automatic(directory)
    except FileNotFoundError:
        return True
    except (OSError, ValueError):
        return False


def set_automatic(enabled: bool) -> bool:
    """Change future recording only, without clearing existing records."""
    if type(enabled) is not bool:
        return False
    try:
        with _directory(write=True) as directory:
            if _automatic(directory) == enabled:
                return True
            if enabled:
                os.unlink(OPT_OUT, dir_fd=directory)
            else:
                fd = os.open(OPT_OUT, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                try:
                    os.fchmod(fd, 0o600)
                    os.fsync(fd)
                finally:
                    os.close(fd)
            os.fsync(directory)
            return True
    except (OSError, ValueError):
        return False


def list_items() -> list[dict]:
    """Return independently validated history rows, newest first, or raise on unsafe state."""
    return _load()[::-1]


def remember(question: str, answer: str) -> bool:
    """Save one ordinary completed local answer, subject to strict content checks."""
    turn = _clean(question, answer)
    if turn is None:
        return False
    try:
        with _directory(write=True) as directory:
            if not _automatic(directory):
                return False
            data = _read(directory)
            if data["next_id"] >= MAX_ID:
                return False
            data["turns"].append({"id": data["next_id"], **turn})
            data["turns"] = data["turns"][-LIMIT:]
            data["next_id"] += 1
            _save(directory, data)
            return True
    except (OSError, ValueError):
        return False


def _words(text: str) -> set[str]:
    return {word for word in re.findall(r"[^\W_]+", text.casefold()) if len(word) > 1 and word not in _STOP_WORDS}


def _search(rows: list[dict], text: str, count: int) -> list[dict]:
    if not _clean_text(text):
        return []
    terms = _words(text)
    if not terms:
        return []
    scored = []
    for row in rows:
        question, answer = _words(row["question"]), _words(row["answer"])
        score = 2 * len(terms & question) + len(terms & answer)
        if score:
            scored.append((score, row["id"], row))
    return [row for _, _, row in sorted(scored, reverse=True)[:count]]


def _note(row: dict) -> str:
    return f"Question: {row['question']} Answer: {row['answer']}"


def retrieve(text: str) -> list[str]:
    """Return at most two relevant historical notes for explicitly past-focused questions."""
    if not _clean_text(text):
        return []
    query = _request(text)
    if query is None and not _PAST.search(text):
        # Ordinary new queries must never resurrect old answers simply because
        # they share a topic. Current-session follow-ups use their own context.
        return []
    try:
        rows = _load()
    except (OSError, ValueError):
        return []
    if query is not None and query[0] == "last":
        selected = rows[-1:]
    else:
        selected = _search(rows, query[1] if query is not None else text, 2)
    return [_note(row) for row in selected]


def _display(rows: list[dict], *, empty: str = "No saved conversations matched.") -> str:
    if not rows:
        return empty
    return "\n".join(f"{row['id']}. {_note(row)}" for row in rows)


def handle(text: str) -> str | None:
    """Answer explicit history searches locally, without model or action calls."""
    query = _request(text)
    if query is None:
        return None
    if query[0] == "search" and not _clean_text(query[1]):
        return "Please search with a non-sensitive topic."
    try:
        rows = _load()
    except (OSError, ValueError):
        return "I couldn't read your conversation history."
    if query[0] == "last":
        return _display(rows[-1:], empty="There are no saved conversations yet.")
    return _display(_search(rows, query[1], 2))


def forget_item(idx: int) -> bool:
    if type(idx) is not int or not 1 <= idx < MAX_ID:
        return False
    try:
        with _directory(write=True) as directory:
            data = _read(directory)
            turns = data["turns"]
            data["turns"] = [row for row in turns if row["id"] != idx]
            if len(turns) == len(data["turns"]):
                return False
            _save(directory, data)
            return True
    except (OSError, ValueError):
        return False


def clear_items() -> bool:
    try:
        with _directory(write=True) as directory:
            data = _read(directory, allow_corrupt=True)
            data["turns"] = []
            _save(directory, data)
            return True
    except (OSError, ValueError):
        return False


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Review or clear private local Freefall conversation history.")
    sub = parser.add_subparsers(dest="operation", required=True)
    sub.add_parser("list")
    search = sub.add_parser("search")
    search.add_argument("terms", nargs="+")
    forget = sub.add_parser("forget")
    forget.add_argument("id", type=int)
    sub.add_parser("clear")
    args = parser.parse_args(argv)
    if args.operation == "forget":
        ok = forget_item(args.id)
        print("Conversation forgotten." if ok else "Couldn't remove that conversation.")
        return 0 if ok else 1
    if args.operation == "clear":
        ok = clear_items()
        print("Conversation history cleared." if ok else "Couldn't clear conversation history.")
        return 0 if ok else 1
    try:
        rows = _load()
    except (OSError, ValueError):
        print("Couldn't read conversation history.")
        return 1
    if args.operation == "search":
        text = " ".join(args.terms)
        if not _clean_text(text):
            print("Please search with a non-sensitive topic.")
            return 1
        rows = _search(rows, text, 20)
    else:
        rows = rows[::-1]
    print(_display(rows))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
