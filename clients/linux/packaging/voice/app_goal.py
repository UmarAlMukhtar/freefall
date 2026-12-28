"""Separate one explicit app activation from a natural in-app outcome."""

from __future__ import annotations

import re

import local_actions

PREFIX = re.compile(
    r"^(?:(?:please|(?:can|could|would|will)\s+you|i want you to|actually|okay|ok|now)[\s,:;.!?—–-]+)+",
    re.I,
)
SEQUENCE = re.compile(
    r"^(open|launch|start|switch to|focus)\s+(?:the\s+)?([\w .-]{1,80}?)"
    r"(?:,?\s+and(?:\s+then)?\s+|,?\s+then\s+)(.+)$",
    re.I,
)
OPEN_VERBS = {"open", "launch", "start"}
DIRECT = re.compile(r"^(?:click|press|tap|select|scroll|choose)\b", re.I)
LOCAL_SECOND = re.compile(r"^(?:open|launch|start|(?:set |turn )?(?:the )?(?:volume|brightness))\b", re.I)


def split_goal(text: str) -> tuple[str, str, str] | None:
    """Identify a candidate; the hosted boundary validates it before activation.

    Existing local pairs and direct open-and-click retain their original routes.
    No app lookup, model, or side effect occurs here.
    """
    if not isinstance(text, str) or not text.isprintable():
        return None
    match = SEQUENCE.fullmatch(PREFIX.sub("", text.strip()))
    if match is None:
        return None
    verb, app, goal = match.groups()
    verb = verb.casefold()
    app = local_actions.clean(app).removesuffix(" app").strip()
    goal = PREFIX.sub("", goal.strip())
    if not app or not goal or re.match(r"^share\b", goal, re.I):
        return None
    if verb in OPEN_VERBS and (
        DIRECT.match(goal)
        or (LOCAL_SECOND.match(goal) and (app in local_actions.APP_ALIASES or app in {"browser", "web browser"}))
    ):
        return None
    return verb, app, goal
