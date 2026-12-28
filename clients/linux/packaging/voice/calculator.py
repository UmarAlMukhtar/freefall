"""Small, deterministic arithmetic commands for the Linux voice assistant.

Only complete, supported expressions are executed. Number words are parsed
locally and the app receives a computed numeric result, never spoken text.
"""

from decimal import Decimal, InvalidOperation, localcontext
import os
from pathlib import Path
import re
import subprocess

MAX_MAGNITUDE = Decimal("1000000000000")
SMALL = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve "
        "thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))
SCALES = {"thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000}
OPERATORS = {
    "+": ("plus", "added to", "+"),
    "-": ("minus", "less", "−", "-"),
    "*": ("multiplied by", "times", "×", "*"),
    "/": ("divided by", "over", "÷", "/"),
}
DIGITS = re.compile(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)")
CALCULATOR_PREFIX = re.compile(r"^(?:open|launch|start|show|use) (?:the )?calculator (?:and|to)\s+")


_GROUPED_DIGITS = re.compile(r"[+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_EXPRESSION_PREFIX = re.compile(r"^(?:calculate|compute|solve|work out|what is|what's|how much is)\s+")
_OPERATION_VERB = re.compile(r"^(add|subtract|multiply|divide)\s+")
_POLITE_PREFIX = re.compile(r"^(?:please|can you|could you|would you)\s+")
_POLITE_SUFFIX = re.compile(r"\s+please$")
_OPERATOR_PATTERNS = {
    operator: tuple(
        re.compile(re.escape(alias) if alias in "+-*/×÷−" else rf"\b{re.escape(alias)}\b") for alias in aliases
    )
    for operator, aliases in OPERATORS.items()
}


def integer_words(words: list[str]) -> int | None:
    """Parse English whole numbers with ordered, conventional place values."""
    if not words:
        return None
    total = 0
    group = 0
    previous = ""
    last_scale = 10**12
    for word in words:
        if word == "and":
            if previous not in ("hundred", *SCALES):
                return None
        elif word in SMALL:
            value = SMALL[word]
            if previous in SMALL or previous in TENS and not 0 < value < 10:
                return None
            group += value
        elif word in TENS:
            if previous in SMALL or previous in TENS:
                return None
            group += TENS[word]
        elif word == "hundred":
            if previous not in SMALL or not 1 <= group <= 9:
                return None
            group *= 100
        elif word in SCALES:
            scale = SCALES[word]
            if not group or scale >= last_scale or previous == "and":
                return None
            total += group * scale
            group = 0
            last_scale = scale
        else:
            return None
        previous = word
    if previous == "and":
        return None
    return total + group


def number(text: str) -> Decimal | None:
    text = text.strip()
    if not text or len(text) > 100:
        return None
    # Numeric commas only when each subsequent grouping contains three digits.
    if _GROUPED_DIGITS.fullmatch(text):
        text = text.replace(",", "")
    try:
        if DIGITS.fullmatch(text):
            result = Decimal(text)
        else:
            words = text.replace("-", " ").split()
            sign = -1 if words and words[0] in ("negative", "minus") else 1
            if sign == -1:
                words = words[1:]
            if "point" in words:
                if words.count("point") != 1:
                    return None
                index = words.index("point")
                whole = integer_words(words[:index]) if index else 0
                fraction = words[index + 1 :]
                if whole is None or not fraction or not all(w in SMALL and SMALL[w] < 10 for w in fraction):
                    return None
                result = sign * Decimal(f"{whole}." + "".join(str(SMALL[w]) for w in fraction))
            else:
                whole = integer_words(words)
                if whole is None:
                    return None
                result = sign * Decimal(whole)
    except (InvalidOperation, ValueError):
        return None
    if abs(result) > MAX_MAGNITUDE:
        return None
    return result


def split_expression(text: str, *, allow_spoken_time: bool = False) -> tuple[Decimal, str, Decimal] | None:
    """Return an explicitly requested binary operation or no match."""
    # First try complete infix expressions. This also handles "add 2 plus 3",
    # which is a common spoken command.
    expression_prefix = _EXPRESSION_PREFIX.match(text)
    body = text[expression_prefix.end() :] if expression_prefix else text
    if allow_spoken_time and expression_prefix:
        # Speech recognition can drop the final consonant in "times".
        left_text, separator, right_text = body.partition(" time ")
        if separator:
            left, right = number(left_text), number(right_text)
            if left is not None and right is not None:
                return left, "*", right
    verb = _OPERATION_VERB.match(body)
    requested_operator = {"add": "+", "subtract": "-", "multiply": "*", "divide": "/"}.get(verb[1] if verb else "")
    if verb:
        body = body[verb.end() :]
    for operator, patterns in _OPERATOR_PATTERNS.items():
        if requested_operator and operator != requested_operator:
            continue
        for pattern in patterns:
            for match in pattern.finditer(body):
                left = number(body[: match.start()])
                right = number(body[match.end() :])
                if left is not None and right is not None:
                    return left, operator, right

    # Verb forms express operation and operand order explicitly.
    prefixes = (
        (r"add (.+?) (?:and|to|with) (.+)", "+", False),
        (r"subtract (.+?) from (.+)", "-", True),
        (r"subtract (.+?) (?:and|by) (.+)", "-", False),
        (r"multiply (.+?) (?:by|and|with) (.+)", "*", False),
        (r"divide (.+?) (?:by|and) (.+)", "/", False),
        (r"what is the sum of (.+?) and (.+)", "+", False),
        (r"what is the product of (.+?) and (.+)", "*", False),
    )
    for pattern, operator, reverse in prefixes:
        m = re.fullmatch(pattern, text)
        if not m:
            continue
        left, right = (number(operand) for operand in m.groups())
        if left is not None and right is not None:
            return (right, operator, left) if reverse else (left, operator, right)
    return None


def display_number(value: Decimal) -> str:
    if value == 0:
        return "0"
    rendered = format(value, "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


# Carry only the desktop connection and localization/configuration variables.
# In particular, planner credentials and Freefall's owner token are excluded.
DESKTOP_ENVIRONMENT = (
    "HOME",
    "PATH",
    "LANG",
    "LANGUAGE",
    "DISPLAY",
    "XAUTHORITY",
    "WAYLAND_DISPLAY",
    "DBUS_SESSION_BUS_ADDRESS",
    "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE",
    "XDG_SESSION_DESKTOP",
    "XDG_CURRENT_DESKTOP",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_DATA_DIRS",
    "XDG_CONFIG_DIRS",
    "GTK_THEME",
    "GDK_BACKEND",
    "GSK_RENDERER",
    "GTK_A11Y",
    "NO_AT_BRIDGE",
    "AT_SPI_BUS_ADDRESS",
    "ATSPI_DBUS_IMPLEMENTATION",
)


def desktop_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if key in DESKTOP_ENVIRONMENT or key.startswith("LC_")}


def systemd_user_available() -> bool:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    return bool(os.environ.get("INVOCATION_ID") and runtime and (Path(runtime) / "systemd/private").is_socket())


def show_in_calculator(result: Decimal) -> None:
    argv = ["/usr/bin/gnome-calculator", f"--equation={display_number(result)}"]
    env = desktop_environment()
    if systemd_user_available():
        # A transient sibling service owns the launched application. Pausing
        # Freefall, or stopping its service, cannot kill that sibling.
        subprocess.run(
            [
                "/usr/bin/systemd-run",
                "--user",
                "--collect",
                "--quiet",
                "--service-type=exec",
                "--property=StandardInput=null",
                "--property=StandardOutput=null",
                "--property=StandardError=null",
                "--",
                *argv,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=5,
            env=env,
            start_new_session=True,
        )
    else:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )


def calculate(text: str) -> str | None:
    """Execute a complete, bounded arithmetic command.

    Return None for unsupported text so the caller can try another intent.
    Explicit requests to use Calculator display the calculated result there.
    """
    if not isinstance(text, str) or len(text) > 256:
        return None
    text = " ".join(text.casefold().split()).rstrip("?! .")
    text = _POLITE_PREFIX.sub("", text)
    text = _POLITE_SUFFIX.sub("", text)
    app = CALCULATOR_PREFIX.match(text)
    if app:
        text = text[app.end() :]
    operands = split_expression(text, allow_spoken_time=app is None)
    if operands is None:
        return None
    left, operator, right = operands
    with localcontext() as context:
        context.prec = 28
        if operator == "+":
            result = left + right
        elif operator == "-":
            result = left - right
        elif operator == "*":
            result = left * right
        elif right == 0:
            return "Cannot divide by zero."
        else:
            result = left / right
    symbols = {"*": "×", "/": "÷", "-": "−", "+": "+"}
    answer = f"{display_number(left)} {symbols[operator]} {display_number(right)} = {display_number(result)}"
    if app:
        try:
            show_in_calculator(result)
        except (OSError, subprocess.SubprocessError):
            return answer + ". Calculator could not be opened."
    return answer
