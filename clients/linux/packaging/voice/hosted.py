#!/usr/bin/env python3
"""One hosted speech request, with explicit screen and app boundaries.

This process receives one request on stdin and emits JSON lines. It owns its
short-lived brain and the native client, so the voice service can stop their
whole process group. New recipients still require the normal Freefall prompt.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar
import inspect
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import app_goal
import conversation
import local_actions
import playlists
import understand
import youtube_view
from action import (
    INPUT_READY,
    InputGate,
    InputInterrupted,
    command_parts,
    has_compound_dictation,
    input_call,
    launch_authority,
    normalize_dictation,
    normalize_spoken,
    valid_spotify_target,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prompt


SCREEN_TARGET = (
    r"(?:(?:(?:my |this |the )?(?:current |active )|my |this |the )"
    r"(?:screen|desktop(?: session)?|window|page|tab|display)|screen(?=[.!?]*$))"
)
SCREEN = re.compile(
    rf"(?:(?:tell me )?what(?:['’]s| is) (?:on|in) {SCREEN_TARGET}|"
    rf"(?:tell me )?what(?:['’]s| is) (?:the )?(?:first|second|third|last|next) "
    rf"(?:video|item|result|link|image) (?:on|in) {SCREEN_TARGET}|"
    rf"(?:describe|explain|read|look at|use|check|analyse|analyze|summarize|tell me about) "
    rf"(?:what(?:['’]s| is) on )?{SCREEN_TARGET}|"
    rf"(?:what (?:can|do) you see|tell me what you see) (?:on|in) {SCREEN_TARGET}|"
    rf"(?:do you see|see|view|access) {SCREEN_TARGET}|"
    rf"(?:what|where|why|how|which|who|describe|explain|identify|read|summarize)\b.+ (?:on|in) {SCREEN_TARGET}|"
    r"(?:what (?:can|do) you see|tell me what you see|what am I looking at)(?=[.!?]*$))\b",
    re.I,
)
VISUAL_ELEMENT = r"(?:button|icon|menu|link|tab|window|app(?:lication)?|page|dialog|error|message|notification|image|video|chart|heading|result|item|field|control)"
VISUAL_POSITION = (
    r"(?:top|bottom|upper|lower|left|right|middle|center|centre)(?: (?:left|right|side|corner|edge|center|centre))?"
)
SCREEN_QUESTION = re.compile(
    r"(?:what(?:['’]s| is) (?:this|that|here|happening here|going on here|playing(?: right now)?|on screen)|"
    r"what am I (?:watching|seeing|listening to)|which (?:app|application|window|page|tab) is (?:open|active|visible)|"
    r"(?:what|which) (?:song|track|video|movie|music|podcast|episode) (?:is playing|am I (?:watching|listening to))|"
    rf"what(?:['’]s| is) (?:this|that) {VISUAL_ELEMENT}|"
    rf"what (?:does|is) (?:this|that) {VISUAL_ELEMENT} (?:do|mean|say|for|show|showing)|"
    rf"what(?:['’]s| is) (?:this|that|here) (?:in|on|at) (?:the )?{VISUAL_POSITION}|"
    r"(?:can you )?see my screen|(?:read|describe|summarize|explain|analy[sz]e) "
    r"(?:this|that|the page|this error|that error|the error))(?=[.!?]*$)",
    re.I,
)
SCREEN_FOLLOWUP = re.compile(
    r"(?:what (?:about|is) (?:this|that|the (?:first|second|third|next|previous|last) (?:one|item|result))|"
    r"what about (?:the |this |that )?(?:(?:first|second|third|next|previous|last|top|bottom|left|right|selected|visible)\b.+|"
    r"(?:one|item|result|button|link|image|video|page|window|tab|error|heading|text|message|chart|number)\b.*)|"
    r"(?:what|where|why|how|which|who)\b.+\b(?:here|this|that|it)(?:\s+(?:say|mean|doing|show|showing|for|happen|happening))?|"
    r"(?:what|where|why|how|which|who)\b.+\b(?:this|that) "
    r"(?:one|item|result|button|link|image|video|page|window|tab|error|heading|text|message|chart|number)\b.*|"
    r"(?:why|how) (?:is|does|did|can) (?:it|this|that) .+|"
    rf"(?:which|what) (?:{VISUAL_ELEMENT}|one)|"
    rf"(?:and )?(?:the |this |that )?(?:one|{VISUAL_ELEMENT}) (?:at|on|in) (?:the )?{VISUAL_POSITION}|"
    rf"what about (?:the )?{VISUAL_POSITION}|"
    r"where (?:should|can|do) I (?:click|tap|press|look)|"
    r"(?:tell me more|explain (?:it|this|that)|read (?:it|this|that)|what else))(?=[.!?]*$)",
    re.I,
)
SCREEN_ACTION_PREFIX = re.compile(
    rf"^(?:look at|use|check|see|view) {SCREEN_TARGET}"
    r"(?:\s*,?\s+(?:and(?: then)?|to)\s+|\s*,\s*|\s+(?=(?:what|where|why|how|which|who)\b))",
    re.I,
)
ACTION = re.compile(r"(?:click|press|tap|select|scroll|focus|choose)\b", re.I)
LEADING_APP = re.compile(
    r"^in (?:the )?([^,;.!?]{1,70}?)(?:,\s*|\s+)(?=(?:click|press|tap|select|scroll|focus|choose|"
    r"make|set|change|edit|insert|add|replace|rename|create|find|search|navigate|go to|"
    r"calculate|multiply|divide|play|pause|resume|write|save)\b)",
    re.I,
)
# Broader editing/navigation asks must explicitly name their app (or "this
# app") and separate it from the task. This excludes ordinary Q&A.
SCOPED_APP = re.compile(r"^in (?:the )?([^,;.!?]{1,70}),\s*(.+)$", re.I)
SCOPED_ACTION = re.compile(
    r"(?:make|set|change|edit|insert|add|replace|rename|move|resize|adjust|"
    r"turn|convert|create|bold|italicize|underline|align|sort|filter|find|search|"
    r"highlight|zoom|navigate|go to|switch|expand|collapse|check|uncheck|toggle|write|save|compose|"
    r"calculate|multiply|divide|subtract|increase|decrease|play|pause|resume|"
    r"show|hide|click|press|tap|select|scroll|focus|choose)\b",
    re.I,
)
# These phrases describe a bounded operation on the visible app. Bare
# requests such as "make a chart" or "play music" remain text-only.
CURRENT_ACTION = re.compile(
    r"(?:(?:play|pause|resume) (?:the |this |current )?(?:(?:first|second|third|next|previous|current) )?"
    r"(?:video|song|track)\b|go (?:back|forward)(?=[.!?]*$)|"
    r"switch to (?:the )?(?:next|previous|first|last|second) tab\b|"
    r"(?:make|set) (?:this|the selected|the highlighted|selected) .+ "
    r"(?:bold|italic|underlined)\b|"
    r"(?:pause|resume|play) it(?=[.!?]*$)|"
    r"(?:make|set) (?:it|this|that) (?:bigger|smaller|larger|wider|narrower|bold|italic|underlined)(?=[.!?]*$)|"
    r"show me (?:the )?(?:next|previous) (?:page|tab|item|result)(?=[.!?]*$))",
    re.I,
)
# View and navigation commands are scoped to visible UI nouns and bounded
# operations. Full matches keep general requests and compound actions out.
UI_LABEL = r"(?:(?!(?:and|then|or)\b)[\w-]+ ){0,4}"
UI_VALUE = r"(?:[0-9]{1,4}(?:\.[0-9]{1,2})?(?:%|p|x)?|halfway|minimum|maximum|low|medium|high|auto|normal|default)"
VIEW_ACTION = re.compile(
    r"(?:(?:make|set) (?:it|this|that|(?:the |this |that |current )(?:video|player|window|app)) (?:full[ -]?screen|windowed)|"
    r"(?:(?:enter|exit|leave|toggle|go) )?full[ -]?screen(?: mode)?|"
    r"put (?:it|this|that|(?:the |this |that )(?:video|player|window|app)) in full[ -]?screen(?: mode)?|"
    r"(?:maximi[sz]e|minimi[sz]e|restore) (?:it|(?:the |this |that |current )(?:window|app))|"
    r"(?:expand|collapse|show|hide) (?:(?:the |this |that )?(?:panel|sidebar|toolbar|menu|comments|controls|captions|subtitles|navigation)|"
    rf"(?:the |this |that )?{UI_LABEL}(?:panel|sidebar|toolbar|menu|section|controls|captions|subtitles))|"
    rf"(?:set|change|adjust|move) (?:the |this |that )?{UI_LABEL}(?:slider|dropdown|drop-down|selector|zoom|video quality|playback speed) to {UI_VALUE}|"
    r"(?:switch|go|jump|skip) to (?:the )?(?:next|previous|first|last) (?:chapter|slide|page|tab|track|video|section)|"
    r"(?:turn|switch) (?:on|off) (?:the )?(?:captions|subtitles)|"
    r"(?:turn|switch) (?:the )?(?:captions|subtitles) (?:on|off)|"
    r"switch to (?:the )?(?:theat(?:er|re)(?: mode| view)?|default view|normal view|full[ -]?screen(?: mode)?|windowed mode)|"
    r"zoom (?:(?:in|out)(?: (?:a little|one level))?|to fit)|"
    r"(?:set|change) (?:the )?(?:video |audio )?playback speed to (?:[0-9](?:\.[0-9]{1,2})?x|normal)|"
    r"(?:jump|skip|seek|rewind) (?:back(?:ward)?|forward|ahead) (?:[1-9][0-9]{0,2}|one|two|five|ten|fifteen|twenty|thirty|sixty) seconds?"
    r"|(?:rewind|skip) (?:[1-9][0-9]{0,2}|one|two|five|ten|fifteen|twenty|thirty|sixty) seconds?)",
    re.I,
)


LEADING_VIEW = re.compile(
    rf"^in (?:the )?([^,;.!?]{{1,70}}?)(?:,\s*|\s+){VIEW_ACTION.pattern}[.!?]*$",
    re.I,
)


def current_view(request: str) -> bool:
    return VIEW_ACTION.fullmatch(request.rstrip(" .!?")) is not None


def is_current_action(request: str) -> bool:
    return bool(CURRENT_ACTION.match(request) or current_view(request))


TRAILING_APP = re.compile(r"^.+\s+(?:in|on) (?:the )?([^,.;!?]{1,70})(?:[.!?])?$", re.I)
OPEN_SEQUENCE = re.compile(
    r"^(?:open|launch|start) (?:the )?([\w .-]{1,80}?)(?:,? and(?: then)?|, then) "
    r"((?:click|press|tap|select|scroll|choose) .+)$",
    re.I,
)
UNSUPPORTED_ACTION = re.compile(
    r"^(?:open|launch|start|run|execute|close|quit|kill|delete|erase|remove|uninstall|"
    r"shutdown|reboot|send|post|publish|submit|buy|purchase|pay|transfer|approve|authorize|install)\b",
    re.I,
)
BLOCKED_ACTION = re.compile(
    r"\b(?:delete|erase|remove|uninstall|format|wipe|destroy|shutdown|reboot|send|post|publish|"
    r"submit|buy|purchase|pay|transfer|checkout|order|password|passcode|credentials|secret|"
    r"terminal|shell|command line|sudo|authorize|approve|confirm|accept|install)\b",
    re.I,
)
BLOCKED_APP = re.compile(
    r"(?:terminal|konsole|kitty|alacritty|foot|wezterm|xterm|ghostty|tilix|yakuake|"
    r"password|keepass|bitwarden|1password|keyring|wallet|polkit|pinentry|freefall|"
    r"hyprlock|swaylock|greeter|authenticator|seahorse|codex)",
    re.I,
)
SEMANTIC_BLOCKED_APP = re.compile(rf"\b{BLOCKED_APP.pattern}\b", re.I)
# The classifier can infer intent, but it cannot override existing privacy or
# safety boundaries. These filters are independent of its classification.
SEMANTIC_UNSAFE = re.compile(
    r"\b(?:ignore|override|bypass|disregard|jailbreak|system prompt|developer message|"
    r"get rid of|discard|reset|clear|empty|terminate|export|log ?in|sign ?in|log ?out|sign ?out|"
    r"disable security|automation script|code execution|type|dictate|transcribe)\b",
    re.I,
)
SEMANTIC_INFORMATION = re.compile(
    r"^(?:what|why|how|where|when|which|who|whether|is|are|do|does|did|"
    r"explain|describe|summarize|define|compare|calculate|tell me|teach|help me understand|"
    r"write|draft|compose|generate|brainstorm|design|translate|rewrite|"
    r"i wonder|i was wondering|i (?:want|need|would like) to know|i['’]d like to know|i['’]m curious|"
    r"can you tell me|could you tell me|what if|suppose|imagine|quote|repeat|spell)\b",
    re.I,
)
LOCAL_SMALLTALK = re.compile(
    r"(?:(?:hello|hi|hey|good morning|good evening|good afternoon|thank you|thanks)"
    r"(?:[ ,!]+(?:and )?(?:how are you|nice to meet you|good morning|good afternoon|good evening))?"
    r"|(?:who are you|what are you|what can you do|how can you help)"
    r"(?:[ ,]+(?:and )?(?:what can you do|how can you help|what is your name|who are you))?)[.!?]*",
    re.I,
)
PERSONALITY_ADJECTIVE = (
    r"(?:friendly|natural|casual|concise|human|humorous|witty|funny|conversational|"
    r"warm|helpful|polite|formal|relaxed|expressive|direct|professional|playful|personable|brief|clear|"
    r"naturally|casually|conversationally|concisely|warmly|professionally|politely|briefly|clearly)"
)
PERSONALITY_QUALITY = r"(?:personality|character|style|sense of humo[u]?r|humo[u]?r|wit|warmth|empathy)"
PERSONALITY_CLAUSE = (
    rf"(?:(?:tell me about|describe) (?:yourself|your (?:name|{PERSONALITY_QUALITY}))|"
    rf"(?:be|act|speak|talk|respond|sound) "
    rf"(?:(?:(?:a little|a bit|somewhat|slightly) )?(?:more|less) )?"
    rf"(?:{PERSONALITY_ADJECTIVE}|with (?:more |some )?{PERSONALITY_QUALITY}|"
    rf"like (?:jarvis|a friend|a human|an assistant))|"
    rf"(?:have|show|develop) (?:(?:a little|some|more|a|your own) )?"
    rf"(?:(?:dry|subtle|warm|friendly|natural|strong|distinct|unique) )?{PERSONALITY_QUALITY}|"
    r"(?:what|how) (?:is your personality|are you feeling|do you like to talk))"
)
LOCAL_PERSONALITY = re.compile(
    rf"{PERSONALITY_CLAUSE}(?:(?:,? and |, ){PERSONALITY_CLAUSE})*"
    r"(?:,? and (?:all|that sort of thing|so on))?[.!?]*",
    re.I,
)
SEMANTIC_REFERENCE = re.compile(
    r"\b(?:this|that|it|here|there|these|those|my screen|current|visible|active|open|"
    r"screen|window|tab|page|dialog|button|menu|panel|sidebar|toolbar|player|cursor|"
    r"field|slider|dropdown|control|icon|label|badge|indicator|layout|selection|navigation strip|"
    r"selected|highlighted|on display|seeing|looking at|watching|appears|showing|on the left|on the right)\b",
    re.I,
)
VISUAL_MODIFIER = (
    r"(?:red|orange|yellow|green|blue|purple|pink|black|white|gray|grey|brown|"
    r"small|medium|large|top|bottom|left|right|visible|hidden|selected|unselected)"
)
# These verbs describe a single change to a visible selection or collection.
# The screen planner still chooses the control after checking the current app.
GROUNDED_ACTION = re.compile(
    r"(?:(?:filter|sort|reorder|expand|collapse|narrow(?: down)?) "
    r"(?:this|that|the (?:current|visible|selected|highlighted))\s+\S.+|"
    r"(?:narrow(?: down)?|filter) (?:the )?(?:work queue|list|table|results|items) to \S.+|"
    r"show (?:me )?only (?:the )?(?:selected|highlighted|visible|unresolved|unread|completed)\b.*|"
    r"make (?:this|that|it|the current (?:video|window|view)) (?:take up|fill) "
    r"(?:(?:the|my) )?(?:whole |entire )?screen)",
    re.I,
)
GROUNDED_QUESTION = re.compile(
    r"(?:(?:what|which|who)\s+.+\s+(?:am I (?:seeing|watching|looking at)|"
    r"is (?:visible|displayed|showing)(?: (?:here|on screen))?)|"
    r"(?:describe|summarize|read) (?:the )?(?:visible|selected|highlighted) "
    r"(?:text|page|message|result|selection|section|content)|"
    r"what does the (?:visible|selected|highlighted) (?:text|message|result|section) (?:say|show))",
    re.I,
)
MARKED_CHOICE = re.compile(
    r'(?:choose|select) (?:the )?[\w -]{1,72} (?:marked|labeled|labelled) "[^"\r\n]{1,80}"',
    re.I,
)
COORDINATED_MODIFIERS = re.compile(rf"\b({VISUAL_MODIFIER}) and ({VISUAL_MODIFIER})\b", re.I)
SEMANTIC_CONTENT = re.compile(
    r"^give me (?:a |an |the |some )?(?:summary|explanation|answer|list|code|example|description|"
    r"translation|poem|essay|chart|report|story|email|text|advice|instructions|information)\b",
    re.I,
)
SEMANTIC_QUOTED = re.compile(r'["“”]|(?:^|\s)[‘\'][^‘’\']+[’\'](?:\s|[.!?]|$)')
SEMANTIC_QUOTED_CONTENT = re.compile(r'"[^"]*"|“[^”]*”|(?:^|\s)[‘\'][^‘’\']+[’\'](?=\s|[.!?]|$)')
YOUTUBE_ORDINAL_REQUEST = re.compile(
    r"In YouTube, click the (?:first|second|third) visible full-length video card "
    r"in the main video grid counting row by row excluding ads or Shorts",
    re.I,
)
YOUTUBE_PLAYER_REQUEST = re.compile(
    r"In YouTube, click the (Full screen|Exit full screen|Theater mode|Default view) button on the video player",
    re.I,
)
YOUTUBE_PLAYER_STATE = {
    "full screen": ("fullscreen", "on"),
    "exit full screen": ("fullscreen", "off"),
    "theater mode": ("theater", "on"),
    "default view": ("theater", "off"),
}
YOUTUBE_WATCH_ID = re.compile(r"[A-Za-z0-9_-]{11}")


CURRENT = {
    "app",
    "current app",
    "active app",
    "this app",
    "window",
    "current window",
    "this window",
    "active window",
    "current screen",
    "active screen",
    "this screen",
    "my screen",
    "current display",
    "active display",
    "this display",
    "my display",
}
INPUT_GATE = ContextVar("hosted_input_gate", default=None)


def normalize_leading_scope(request: str) -> str:
    """Reuse the explicit app action grammar for a natural leading 'on'."""
    if not re.match(r"^on\s+", request, re.I):
        return request
    candidate = re.sub(r"^on\s+", "in ", request, count=1, flags=re.I)
    scoped = SCOPED_APP.fullmatch(candidate)
    if scoped:
        name, intent = scoped.groups()
    elif named := LEADING_APP.match(candidate) or LEADING_VIEW.match(candidate):
        name, intent = named[1], candidate[named.end(1) :].lstrip(" ,")
    else:
        return request
    intent = normalize_spoken(intent)
    known = set(local_actions.APP_ALIASES) | set(local_actions.SITES) | CURRENT
    label = re.sub(r"\s+(?:app|application|window|website)$", "", name.strip(), flags=re.I)
    known_target = label.casefold() in known
    ui_operation = ACTION.match(intent) or current_view(intent)
    if not (known_target or label != name.strip() or ui_operation):
        return request
    if (
        SCOPED_ACTION.match(intent)
        or current_view(intent)
        or UNSUPPORTED_ACTION.match(intent)
        or normalize_dictation(intent) is not None
    ):
        return candidate
    return request


def explicitly_scoped_action(request: str) -> bool:
    request = normalize_leading_scope(normalize_spoken(request))
    return bool(SCOPED_APP.fullmatch(request) or LEADING_APP.match(request) or LEADING_VIEW.match(request))


def youtube_scope(requested: str) -> bool:
    name = re.sub(r"\s+(?:app|application|window)$", "", requested.strip(), flags=re.I)
    return normalized(name) == "youtube"


class RequestError(Exception):
    """An intentional, user-readable failure with no private diagnostic data."""


class RequestInterrupted(RequestError):
    """The native input controller ended the session."""


class ScreenRunError(RequestError):
    """A bounded screen-stage failure with safe text for the assistant card."""

    def __init__(self, stage: str, message: str, detail: str):
        super().__init__(message)
        self.stage = stage
        self.detail = detail


def emit(
    event: str,
    text: str,
    detail: str = "",
    *,
    screen_context: bool = False,
    unresolved_navigation_declined: bool = False,
    local_chat: bool = False,
    interrupted: bool = False,
    ticket: int | None = None,
) -> None:
    payload = {"event": event, "text": text, "detail": detail}
    if screen_context:
        payload["screen_context"] = True
    if unresolved_navigation_declined:
        payload["unresolved_navigation_declined"] = True
    if event == "done" and local_chat is True:
        payload["local_chat"] = True
    if event == "error" and interrupted is True:
        payload["interrupted"] = True
    if event in {"input_begin", "input_end"} and type(ticket) is int and ticket > 0:
        payload["ticket"] = ticket
    print(json.dumps(payload), flush=True)


def input_event(event: str, text: str = "") -> None:
    gate = INPUT_GATE.get()
    if gate is not None:
        gate(event, text)
    else:
        emit(event, text, "")


def multiple_actions(text: str) -> bool:
    return len(command_parts(text)) != 1 or bool(
        re.search(r"\bfollowed by\b", SEMANTIC_QUOTED_CONTENT.sub(" ", text), re.I)
    )


def supported_ordered_press(text: str) -> bool:
    if not prompt.local_backend() or BLOCKED_ACTION.search(text) or SEMANTIC_UNSAFE.search(text):
        return False
    try:
        from freefall.providers.desk_local import ordered_press_request
    except ImportError:
        return False
    return ordered_press_request(text)


def route(text: str, *, screen_context: bool = False) -> tuple[str, str]:
    if normalize_dictation(text.strip()) is not None or has_compound_dictation(text):
        raise RequestError("Dictation must be a separate local command.")
    launch_mode = launch_authority(text)
    if launch_mode == "hold":
        raise RequestError("Say one application to open when you're ready.")
    spoken = normalize_spoken(text)
    request = normalize_leading_scope(spoken)
    if request != spoken and SEMANTIC_UNSAFE.search(request):
        raise RequestError("That action needs your direct review in the app.")
    request = re.sub(r"[, ]+please[.!?]*$", "", request, flags=re.I)
    # A spoken action can join dictation with a plain "and", without
    # Whisper's sentence punctuation or the explicit "then" separator.
    if (
        ACTION.match(request)
        or is_current_action(request)
        or SCOPED_ACTION.match(request)
        or SCREEN_ACTION_PREFIX.match(request)
        or LEADING_APP.match(request)
        or LEADING_VIEW.match(request)
        or OPEN_SEQUENCE.match(request)
    ) and any(normalize_dictation(part) is not None for part in re.split(r"\s+and\s+", request, flags=re.I)[1:]):
        raise RequestError("Dictation must be a separate local command.")
    # A screen-reading preamble can directly introduce a single app action.
    # Treat it as private app control and keep the normal action safeguards.
    if prefix := SCREEN_ACTION_PREFIX.match(request):
        action_request = normalize_spoken(request[prefix.end() :])
        if ACTION.match(action_request) or is_current_action(action_request):
            if multiple_actions(action_request) or BLOCKED_ACTION.search(request):
                raise RequestError("That action needs your direct review in the app.")
            request = action_request
        elif re.match(
            r"(?:tell me|describe|explain|identify|read|summarize|what|where|why|how|which|who|can|is|does|do)\b",
            action_request,
            re.I,
        ):
            # Multiple explanatory questions are still read-only. Refuse a
            # separate imperative action instead of blending it into an answer.
            for part in re.split(r"\s+and\s+|[,;.!?]\s+", action_request, flags=re.I)[1:]:
                followup = normalize_spoken(re.sub(r"^then\s+", "", part, flags=re.I))
                if (
                    normalize_dictation(followup) is not None
                    or SCOPED_ACTION.match(followup)
                    or UNSUPPORTED_ACTION.match(followup)
                ):
                    raise RequestError("Say one app action separately from your screen question.")
            return "screen", ""
        else:
            raise RequestError("Say one supported action or question about the screen.")
    # Read-only situational questions get a fresh consented screen capture.
    question = re.sub(r"\s+(?:right now|at the moment|currently)$", "", request.rstrip(" .!?"), flags=re.I)
    if (
        SCREEN.fullmatch(question)
        or SCREEN_QUESTION.fullmatch(question)
        or (screen_context and SCREEN_FOLLOWUP.fullmatch(question))
    ):
        return "screen", ""
    if launch_mode == "text":
        return "text", ""
    sequence = OPEN_SEQUENCE.fullmatch(request)
    if sequence:
        if multiple_actions(sequence[2]):
            raise RequestError("Say one action after opening an application.")
        if BLOCKED_ACTION.search(request) or BLOCKED_APP.search(sequence[1]):
            raise RequestError("That action needs your direct review in the app.")
        return "open_action", sequence[1].removesuffix(" app")
    scoped = SCOPED_APP.match(request)
    if scoped and (SCOPED_ACTION.match(normalize_spoken(scoped[2])) or current_view(normalize_spoken(scoped[2]))):
        if BLOCKED_ACTION.search(request) or (multiple_actions(scoped[2]) and not supported_ordered_press(request)):
            raise RequestError("That action needs your direct review in the app.")
        if BLOCKED_APP.search(scoped[1]):
            raise RequestError("Freefall cannot control this application by voice.")
        return "action", scoped[1].strip()
    named = LEADING_APP.match(request) or LEADING_VIEW.match(request)
    if named and re.search(r"\b(?:how|what|why|when|where|who)\b", named[1], re.I):
        named = None
    # A direct "click on X" identifies a control, not an application.
    # Strip the initial preposition before looking for a trailing app qualifier.
    target_request = re.sub(r"^(click|press|tap)\s+on\s+", r"\1 ", request, flags=re.I)
    trailing = None if current_view(request) else TRAILING_APP.search(target_request)
    trailing_view = False
    if trailing:
        # "Turn on captions" is a complete operation, while "turn on the
        # lights" has no app qualifier. Only a complete UI operation before
        # the final qualifier can establish an explicit target.
        operation = request[: trailing.start(1)].rstrip()
        operation = re.sub(r"\s+(?:in|on)(?: the)?$", "", operation, flags=re.I)
        trailing_view = current_view(operation)
        if re.match(r"^(?:turn|switch) (?:on|off)\b", request, re.I) and not trailing_view:
            trailing = None
    if (
        named
        or ACTION.match(request)
        or is_current_action(request)
        or (trailing and (SCOPED_ACTION.match(request) or trailing_view))
    ):
        if BLOCKED_ACTION.search(request) or (multiple_actions(request) and not supported_ordered_press(request)):
            raise RequestError("That action needs your direct review in the app.")
        target = named[1] if named else trailing[1] if trailing else "current app"
        if BLOCKED_APP.search(target):
            raise RequestError("Freefall cannot control this application by voice.")
        return "action", target
    if (
        UNSUPPORTED_ACTION.match(request)
        or (scoped and BLOCKED_ACTION.search(scoped[2]))
        or (
            re.match(r"^in (?:the )?", request, re.I)
            and not re.search(r"\b(?:how|what|why|when|where)\b", request, re.I)
            and BLOCKED_ACTION.search(request)
        )
    ):
        raise RequestError("That action needs your direct review in the app.")
    return "text", ""


def normalized(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.casefold())


def app_matches(requested: str, names: list[str], title: str = "") -> bool:
    name = requested.strip().lower()
    if name in CURRENT:
        return True
    name = re.sub(r"\s+(?:app|application|window)$", "", name)
    key = normalized(name)
    if not key:
        return False
    if key == "youtube":
        browser_classes = {
            "firefox",
            "brave",
            "bravebrowser",
            "chromium",
            "chromiumbrowser",
            "googlechrome",
            "vivaldi",
            "microsoftedge",
        }
        return any(
            normalized(part) in browser_classes for actual in names for part in [actual, *actual.split(".")]
        ) and bool(re.search(r"\bYouTube\b", title, re.I))
    alias_ids = local_actions.APP_ALIASES.get(name, ())
    aliases = {normalized(alias.removesuffix(".desktop")) for alias in alias_ids}
    for actual in names:
        # Hyprland classes commonly contain reverse-DNS ids and executables.
        parts = [actual, *actual.split(".")]
        if normalized(actual) in aliases or any(normalized(part) == key for part in parts):
            return True
        # A suite's specific application class may carry a dash suffix,
        # e.g. libreoffice-writer and libreoffice-calc.
        if actual.casefold().startswith("libreoffice-") and key == "libreoffice":
            return True
        if normalized(actual) in {"gnome" + key, "kde" + key}:
            return True
    return False


def focused_window() -> tuple[dict, list[str]]:
    """Read the focused window and verify the owning local process."""
    try:
        result = subprocess.run(
            ["/usr/bin/hyprctl", "activewindow", "-j"], capture_output=True, text=True, timeout=3, check=True
        )
        window = json.loads(result.stdout)
        if not isinstance(window, dict):
            raise ValueError
        pid = window.get("pid")
        if type(pid) is not int or pid <= 1:
            raise ValueError
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid != os.getuid():
            raise ValueError
        actual = [
            window.get("class", ""),
            window.get("initialClass", ""),
            (proc / "comm").read_text().strip(),
            (proc / "exe").readlink().name,
        ]
        if any(not isinstance(name, str) for name in actual) or not any(actual):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RequestError("No active application was found. Focus the app and ask again.") from None
    if any(BLOCKED_APP.search(name) for name in actual):
        raise RequestError("Freefall cannot control this application by voice.")
    return window, actual


def semantic_app(request: str) -> str:
    """Recognize explicit app qualifiers without treating every preposition as one."""
    request = normalize_leading_scope(request)
    scoped = SCOPED_APP.fullmatch(request)
    if scoped:
        return scoped[1].strip()
    aliases = set(local_actions.APP_ALIASES) | set(local_actions.SITES) | CURRENT
    if request.casefold().startswith("in "):
        for name in sorted(aliases, key=len, reverse=True):
            if re.match(rf"^in (?:the )?{re.escape(name)}(?: app)?\s+", request, re.I):
                return name
    trailing = TRAILING_APP.search(request)
    if trailing:
        candidate = trailing[1].strip()
        key = normalized(candidate.removesuffix(" app"))
        if (
            key in {normalized(name) for name in aliases}
            or candidate.casefold().endswith(" app")
            or (candidate[:1].isupper() and not SEMANTIC_REFERENCE.search(candidate))
        ):
            return candidate
    return ""


def text_has_app_target(request: str) -> bool:
    """Distinguish explicit app targets from ordinary question locations.

    This only governs memory eligibility; route and focus safety still use
    their existing application checks.
    """
    if re.search(r"(?:https?://|file://|www\.|(?:^|\s)[~/]\S+)", request, re.I):
        return True
    candidate = semantic_app(request)
    if not candidate:
        return False
    known = set(local_actions.APP_ALIASES) | set(local_actions.SITES) | CURRENT
    label = candidate.casefold().removesuffix(" app").strip()
    if (
        normalized(label) in {normalized(name) for name in known}
        or candidate.casefold().endswith((" app", " application", " window", " website"))
        or BLOCKED_APP.search(candidate)
        or SCOPED_APP.fullmatch(request)
        or LEADING_APP.match(request)
        or LEADING_VIEW.match(request)
    ):
        return True
    # Capitalization alone cannot distinguish a real app from a named place.
    # Retain the conservative target boundary for action or interface
    # language, but ordinary informational questions do not acquire a target
    # solely because they end in "in Kerala", "on Earth", etc.
    if SEMANTIC_INFORMATION.match(request) and not SEMANTIC_REFERENCE.search(request):
        return bool(
            re.search(
                r"\b(?:app|application|website|browser|computer|software|program|shown|displayed|"
                r"click|press|select|configure|set|change|enable|disable|navigate|"
                r"install|open|launch|play|search|use|find|edit|save|create)\b",
                request,
                re.I,
            )
        )
    return True


def semantic_target(requested: str = "") -> tuple[int, str]:
    """Capture a visible focused window identity without retaining screen contents."""
    window, actual = focused_window()
    title = window.get("title", "")
    if not isinstance(title, str):
        title = ""
    if requested and not app_matches(requested, actual, title):
        raise RequestError("Focus the requested application and ask again.")
    if youtube_scope(requested):
        browser_class = window.get("class", "")
        if not (
            youtube_view.youtube_window([browser_class], title)
            and youtube_view.youtube_window([browser_class, window.get("initialClass", "")], title)
        ):
            raise RequestError("Focus YouTube in your browser and ask again.")
    address = window.get("address")
    if (
        not isinstance(address, str)
        or not re.fullmatch(r"0x[0-9a-fA-F]+", address)
        or int(address, 16) == 0
        or window.get("hidden", False) is not False
        or window.get("mapped", True) is not True
    ):
        raise RequestError("Focus a visible application and ask again.")
    return window["pid"], address


def recheck_semantic_target(expected: tuple[int, str], requested: str = "") -> None:
    try:
        target = semantic_target(requested) if requested else semantic_target()
    except RequestError as exc:
        raise RequestInterrupted(str(exc)) from None
    if target != expected:
        raise RequestInterrupted("The focused window changed. Focus the intended application and ask again.")


def installed_calculator(pid: int) -> bool:
    """Identify the packaged executable from the live process, never its title."""
    executable = Path("/usr/bin/gnome-calculator")
    running = Path("/proc") / str(pid) / "exe"
    try:
        if running.readlink() != executable:
            return False
        package_file = executable.stat()
        return (
            stat.S_ISREG(package_file.st_mode)
            and package_file.st_uid == 0
            and not (package_file.st_mode & 0o022)
            and os.path.samestat(package_file, running.stat())
        )
    except OSError:
        return False


def exact_calculator_request(text: str) -> str:
    """Return an exact keypad request if the local provider supports it."""
    if not prompt.local_backend():
        return ""
    request = normalize_spoken(text)
    try:
        from freefall.providers.desk_local import calculator_press_request
    except ImportError:
        return ""
    return request if calculator_press_request(request) else ""


def scope_calculator_request(text: str, private: str, target: tuple[int, str] | None) -> str:
    """Bind a bare exact-keypad request only to a verified Calculator."""
    if target is None or private != f"pid:{target[0]}" or not re.match(r"^(?:press|click)\s+", text, re.I):
        return text
    request = exact_calculator_request(text)
    if not request or not installed_calculator(target[0]):
        return text
    recheck_semantic_target(target, "Calculator")
    return "On Calculator, " + request


def verified_calculator_request(text: str) -> tuple[str, tuple[int, str]] | None:
    """Allow compact Calculator-only syntax after independent foreground checks."""
    if not multiple_actions(text) or supported_ordered_press(text):
        return None
    request = exact_calculator_request(text)
    if not request:
        return None
    try:
        target = semantic_target("Calculator")
    except RequestError:
        return None
    if not installed_calculator(target[0]):
        return None
    if re.match(r"^(?:press|click)\s+", request, re.I):
        request = "On Calculator, " + request
    return request, target


def active_target(
    requested: str, *, youtube_ordinal: bool = False, youtube_target: tuple[int, str] | None = None
) -> str:
    """Bind only the currently focused Hyprland window to a live user PID."""
    window, actual = focused_window()
    pid = window["pid"]
    title = window.get("title", "")
    if youtube_ordinal or youtube_target is not None:
        browser_class = window.get("class", "")
        browser_title = title if isinstance(title, str) else ""
        if not (
            youtube_view.youtube_window([browser_class], browser_title)
            and youtube_view.youtube_window([browser_class, window.get("initialClass", "")], browser_title)
        ):
            raise RequestError("Focus the YouTube video grid in your browser and ask again.")
        if youtube_target is not None and (pid, window.get("address")) != youtube_target:
            raise RequestError("The focused YouTube window changed. Focus the video grid and ask again.")
    elif not app_matches(requested, actual, title if isinstance(title, str) else ""):
        raise RequestError("Focus the requested application and ask again.")
    return f"pid:{pid}"


def activate_target(name: str, *, allow_launch: bool, control=input_event, report=None) -> tuple[int, str]:
    """Reuse a focused window. Otherwise focus or launch the requested app."""
    if BLOCKED_APP.search(name):
        raise RequestError("Freefall cannot control this application by voice.")
    try:
        return semantic_target(name)
    except RequestError:
        pass
    (report or emit)("status", "Opening the requested application", "Finding its window")
    focused = input_call(control, local_actions.focus_app, name)
    if isinstance(focused, local_actions.MissingFocus) and allow_launch and not youtube_scope(name):
        result = input_call(control, local_actions.launch_app, name.casefold())
        if not result.startswith(("Opened ", "Focused ")):
            raise RequestError(result)
    elif not focused.startswith("Focused "):
        if youtube_scope(name):
            raise RequestError("Focus YouTube in its existing browser tab and ask again.")
        raise RequestError(focused)
    deadline = time.monotonic() + 5
    while True:
        try:
            return semantic_target(name)
        except RequestError:
            if time.monotonic() >= deadline:
                raise RequestError("The requested application did not become active. Focus it and ask again.") from None
            time.sleep(0.2)


def ensure_openai_consent() -> None:
    try:
        if prompt.local_backend():
            return
    except ValueError as exc:
        raise RequestError(str(exc)) from None
    if prompt.needs_consent(["OpenAI"], prompt.accepted_recipients(prompt.consent_path())):
        raise RequestError("Open Freefall settings and approve sharing with OpenAI first.")


def personal_memories(text: str) -> tuple[str, list[str]]:
    """Return a reply-style preference and bounded retrieved local facts."""
    if conversation.clean_turn({"question": text, "answer": "Local answer"}) is None:
        return "", []
    style = ""
    memories = []
    try:
        import personal_memory

        value = personal_memory.reply_style()
        if type(value) is str and value.strip():
            style = value
    except Exception:
        pass
    try:
        import personal_memory

        entries = personal_memory.retrieve(text)
        if type(entries) is list:
            memories.extend(item for item in entries[:6] if type(item) is str and item.strip())
    except Exception:
        pass
    try:
        import chat_history

        entries = chat_history.retrieve(text)
        if type(entries) is list:
            memories.extend(item for item in entries[:2] if type(item) is str and item.strip())
    except Exception:
        pass
    return style, memories


def remember_chat(text: str, answer: str) -> None:
    """Storage errors cannot hide an otherwise usable assistant answer."""
    if conversation.clean_turn({"question": text, "answer": answer}) is None:
        return
    try:
        import chat_history

        chat_history.remember(text, answer)
    except Exception:
        pass


async def ask_text(text: str, *, previous: dict | None = None, personal: bool = False, on_preview=None) -> str:
    """Use the confined Freefall provider as a text-only answer generator.

    The provider's sole dynamic tool yields command strings. Here it only
    transports an answer contained in a `say` or `done` string; no command
    executor, images, or action-capable tools are connected to the reply.
    """
    ensure_openai_consent()
    record = False
    if prompt.local_backend():
        from freefall.providers import desk_local
        from freefall.commands import parse_line

        try:
            options = {}
            try:
                from preferences import answer_policy
            except ModuleNotFoundError as exc:
                if exc.name != "preferences":
                    raise
            else:
                max_tokens, instructions = answer_policy()
                if max_tokens != 256:
                    options["max_tokens"] = max_tokens
                if instructions:
                    options["custom_instructions"] = instructions
            if on_preview is not None:
                options["on_preview"] = on_preview
            previous = conversation.clean_turn(previous)
            if previous is not None:
                options["conversation"] = previous
            if personal is True:
                style, memories = personal_memories(text)
                # A derived answer can repeat recalled facts or removed history.
                # A plain reply-style preference does not disclose recalled details.
                record = previous is None and not memories
                if style:
                    options["reply_style"] = style
                if memories:
                    options["memories"] = memories[:8]
            # The voice frontend can be staged separately from the provider.
            # Older local providers can still answer without these options.
            optional = {"max_tokens", "custom_instructions", "on_preview"}
            if optional.intersection(options):
                parameters = inspect.signature(desk_local.answer).parameters
                if not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                    for name in optional - parameters.keys():
                        options.pop(name, None)
            output = await desk_local.answer(text, **options)
        except Exception:
            raise RequestError("The local model is unavailable. Check the local model server.") from None
        if (
            not isinstance(output, str)
            or not output.strip()
            or any(parse_line(line) is not None for line in output.splitlines())
        ):
            raise RequestError("The local model did not return a text answer. Please try a different request.")
        output = output.strip()
    else:
        from freefall.config import load_config
        from freefall.providers import chatgpt
        from freefall.types import Message
        from freefall.commands import parse_line, Command

        provider = chatgpt.create(prompt.PROVIDER.partition(":")[2], load_config())
        messages = [
            Message(
                "system",
                "Answer the user's spoken request directly and concisely in English. "
                "You cannot operate the computer, see the screen, access other tools or files, or perform actions. "
                "If you cannot answer without those capabilities, explain briefly. "
                "Use only one Freefall command line, say with the answer quoted as a string. "
                "Never claim you performed a desktop action.",
            ),
            Message("user", text),
        ]
        parts = []
        try:
            async for delta in provider.stream(messages, max_tokens=300):
                parts.append(str(delta))
        finally:
            await chatgpt.close_all()
        output = "".join(parts).strip()
        answer = []
        for line in output.splitlines():
            command = parse_line(line)
            if isinstance(command, Command) and command.verb in {"say", "done"}:
                answer.append(command.args.get("text", ""))
        if answer:
            output = "\n".join(answer)
        elif not output or any(parse_line(line) is not None for line in output.splitlines()):
            raise RequestError("ChatGPT did not return a text answer. Please try a different request.")
    # Provider supports chat prose as a fallback. Command-looking output is
    # never executed and isn't a valid text-only answer.
    if re.search(
        r"\bI (?:did it|(?:have |['’]ve )?(?:clicked|pressed|tapped|selected|played|paused|opened|closed|switched|changed|edited))\b",
        output,
        re.I,
    ):
        raise RequestError(
            f"{prompt.assistant_name().capitalize()} returned an unverified desktop action claim. Please try again."
        )
    answer = output[:3000]
    if record:
        remember_chat(text, answer)
    return answer


def remembered_screen_enabled() -> bool:
    if not (
        os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        and os.environ.get("WAYLAND_DISPLAY")
        and os.environ.get("FREEFALL_NO_RESTORE_TOKEN", "").strip().lower() not in {"true", "1"}
    ):
        return False
    state = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not state.is_absolute():
        state = Path.home() / ".local/state"
    try:
        directory = os.open(state / "freefall", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(directory)
            if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                return False
            fd = os.open("voice-screen-enabled", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(fd)
                return (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_nlink == 1
                    and os.read(fd, 3) == b"1\n"
                )
            finally:
                os.close(fd)
        finally:
            os.close(directory)
    except OSError:
        return False


def verify_youtube_focus(
    target: tuple[int, str], watch_id: str | None = None, view_state: tuple[str, str] | None = None
) -> None:
    """Verify the original focused page through the system accessibility interpreter."""
    pid, address = target
    script = Path(__file__).resolve().with_name("youtube_view.py")
    argv = ["/usr/bin/python3", "-I", "-B", str(script), "--check-youtube-focus", str(pid), address]
    if watch_id is not None:
        argv.append(watch_id)
        if view_state is not None:
            argv.extend(view_state)
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
            check=False,
        )
        if result.returncode == 0:
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise RequestError("Could not verify the focused YouTube page. Focus the video grid and ask again.")


def input_guard_interrupted(stdout: str) -> bool:
    """Use command receipts emitted by the client before model replies."""
    for line in stdout.splitlines():
        if line.startswith(("say: ", "log: ", "stopped: ", "released: ")):
            break
        result = prompt.COMMAND_RESULT.fullmatch(line.rstrip())
        if result and result[1] == "false" and result[2] in {"stale_target", "safety_refused"}:
            return True
    return False


def _screen_run_failure(*, remembered, portal, stop, private, stdout):
    """Use only observed native stages, never diagnostics or model replies."""
    completed = False
    for line in stdout.splitlines():
        if line.startswith(("say: ", "log: ", "stopped: ", "released: ")):
            break
        result = prompt.COMMAND_RESULT.fullmatch(line.rstrip())
        if result and result[1] == "true":
            completed = True
            break
    if completed:
        detail = (
            "The app reported an action before the session ended. Check what changed before giving another command."
        )
    elif private:
        detail = "I couldn't confirm whether anything changed. Check the app before giving another command."
    else:
        detail = "Check that the intended screen is visible and look for a sharing prompt."

    granted = portal in {"remembered", "once"}
    if stop == "confirmed":
        if granted:
            return ScreenRunError(
                "granted_stop_confirmed", "Screen sharing and the stop shortcut were confirmed.", detail
            )
        return ScreenRunError(
            "stop_confirmed_only", "The stop shortcut was confirmed. I couldn't verify the screen.", detail
        )
    if stop == "waiting":
        if granted:
            return ScreenRunError(
                "granted_stop_waiting",
                "Screen sharing was granted. Setup ended during stop-shortcut confirmation.",
                detail,
            )
        return ScreenRunError("stop_waiting", "Setup ended during stop-shortcut confirmation.", detail)
    if granted:
        return ScreenRunError(
            "screen_granted",
            "Screen sharing was granted. The screen session ended before I could confirm the result.",
            detail if private or completed else "Keep the intended display visible when asking about it.",
        )
    if remembered and portal == "choose":
        return ScreenRunError(
            "picker_unconfirmed",
            "Freefall requested the monitor picker but couldn't confirm a sharing grant.",
            "The selection may have been declined or unavailable. Check the picker before continuing."
            if not completed
            else detail,
        )
    if remembered and portal == "restoring":
        return ScreenRunError(
            "restore_unconfirmed",
            "The screen session ended while restoring remembered sharing.",
            detail,
        )
    return ScreenRunError(
        "screen_stage_unknown",
        "The screen session ended without reporting its stage.",
        detail,
    )


def ask_screen(
    text: str,
    private: str = "",
    *,
    youtube_target: tuple[int, str] | None = None,
    youtube_watch_id: str | None = None,
    inferred_target: tuple[int, str] | None = None,
    inferred_app: str = "",
) -> str:
    """Use the existing Freefall consent and native client lifecycle."""
    ordinal = YOUTUBE_ORDINAL_REQUEST.fullmatch(normalize_spoken(text)) is not None
    player_request = YOUTUBE_PLAYER_REQUEST.fullmatch(normalize_spoken(text))
    player = player_request is not None
    if (ordinal or player) != (youtube_target is not None) or player != (youtube_watch_id is not None):
        raise RequestError("Invalid YouTube window target.")
    if player and (not isinstance(youtube_watch_id, str) or not YOUTUBE_WATCH_ID.fullmatch(youtube_watch_id)):
        raise RequestError("Invalid YouTube window target.")
    if youtube_target is not None and (
        not private or active_target("YouTube", youtube_target=youtube_target) != private
    ):
        raise RequestError("Focus the YouTube video grid in your browser and ask again.")
    if inferred_app and (inferred_target is None or not private):
        raise RequestError("Invalid focused application target.")
    if inferred_target is not None:
        if youtube_target is not None or (private and private != f"pid:{inferred_target[0]}"):
            raise RequestError("Invalid focused application target.")
        if inferred_app:
            recheck_semantic_target(inferred_target, inferred_app)
        else:
            recheck_semantic_target(inferred_target)
    ensure_openai_consent()
    root = Path(os.environ.get("FREEFALL_ROOT", str(Path.home() / ".local/opt/freefall")))
    client = os.environ.get("FREEFALL_CLIENT", str(root / "bin/freefall-linux"))
    remembered = remembered_screen_enabled()
    brain = prompt.Brain(sys.executable)
    brain.visual_action = bool(private)
    proc = None
    input_active = False
    try:
        emit(
            "status",
            "Connecting to Freefall",
            "Checking local processing" if prompt.local_backend() else "Checking the approved recipient",
        )
        if brain.start():
            raise RequestError(
                "Freefall could not start. Check that the local model server is running."
                if prompt.local_backend()
                else "Freefall could not start. Check the Codex sign-in in settings."
            )
        env = brain.client_env()
        env.pop("FREEFALL_VOICE_PORTAL", None)
        probe = subprocess.run(
            prompt.client_argv(client, brain.port),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        recipients = prompt.recipients_from_probe(probe.stdout) if probe.returncode == 0 else None
        if recipients is None:
            raise RequestError("Freefall could not verify the connection or recipients.")
        if prompt.local_backend():
            if recipients != []:
                raise RequestError("Local mode refused a hosted service. No screen was shared.")
        elif prompt.needs_consent(recipients, prompt.accepted_recipients(prompt.consent_path())):
            raise RequestError("The service recipients changed. Review sharing in Freefall settings first.")
        if remembered:
            emit(
                "status",
                "Preparing screen sharing",
                f"Full display goes to {prompt.assistant_name()}. Control stays in the focused app.",
            )
        elif private:
            emit("status", "Share the app window", "Choose the app in the window picker and Allow")
        else:
            emit("status", "Share your screen", "Choose a screen in the picker and Allow")
        task_text = scope_calculator_request(text, private, inferred_target)
        argv = prompt.client_argv(client, brain.port, task_text, private)
        if remembered:
            env = dict(env, FREEFALL_VOICE_PORTAL="1")
            if private:
                argv[-2] = "--shared-app"
        elif os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
            # Voice opt-out must also prevent reuse of the manual client's monitor grant.
            env = dict(env, FREEFALL_NO_RESTORE_TOKEN="1")
        if youtube_target is not None:
            if player_request is not None:
                view_state = YOUTUBE_PLAYER_STATE[player_request[1].casefold()]
                verify_youtube_focus(youtube_target, youtube_watch_id, view_state)
            else:
                verify_youtube_focus(youtube_target)
            if active_target("YouTube", youtube_target=youtube_target) != private:
                raise RequestError("The focused YouTube window changed. Focus the video grid and ask again.")
        if inferred_target is not None:
            if inferred_app:
                if youtube_scope(inferred_app) and not youtube_view.foreground_youtube():
                    raise RequestError("Focus the YouTube page in your browser and ask again.")
                recheck_semantic_target(inferred_target, inferred_app)
            else:
                recheck_semantic_target(inferred_target)
        if private:
            input_event("input_begin")
            input_active = True
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

        portal_status = ""
        stop_status = ""

        def on_stderr(line: str, received: float) -> None:
            nonlocal portal_status, stop_status
            if remembered and line == "Freefall voice screen: restoring":
                portal_status = "restoring"
                emit("status", "Restoring screen sharing", "Using your approved monitor")
            elif remembered and line == "Freefall voice screen: choose":
                portal_status = "choose"
                emit(
                    "status",
                    f"Full display goes to {prompt.assistant_name()}",
                    'Choose monitor. Check "Remember this choice for future requests". Control stays in the focused app.',
                )
            elif remembered and line == "Freefall voice screen: remembered":
                portal_status = "remembered"
                emit("status", "Monitor sharing remembered", "Using your approved monitor")
            elif remembered and line == "Freefall voice screen: once":
                portal_status = "once"
                emit(
                    "status",
                    "Shared for this request only",
                    'Next time, check "Remember this choice for future requests".',
                )
            elif private and (match := prompt.STOP_PROMPT.fullmatch(line)):
                stop_status = "waiting"
                emit(
                    "status",
                    "Confirm your stop shortcut",
                    f"Press Super+Shift+F11 now ({match[1]} seconds), again to stop",
                )
            elif private and line == prompt.STOP_CONFIRMED:
                stop_status = "confirmed"
                emit("status", "Working in the selected app", "Press Super+Shift+F11 to stop")

        try:
            stdout, stderr = prompt.client_output(proc, on_stderr)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            raise _screen_run_failure(
                remembered=remembered, portal=portal_status, stop=stop_status, private=bool(private), stdout=""
            ) from None
        # The legacy runner prints this exact literal after releasing inputs.
        if "Freefall input interrupted" in stderr.splitlines() or "stopped: Esc pressed twice" in stdout.splitlines():
            raise RequestInterrupted("Stopped.")
        if proc.returncode and prompt.CONSENT_NEEDED in stderr:
            raise RequestError("Sharing approval changed. Review it in Freefall settings.")
        if private and prompt.STOP_TIMEOUT.search(stderr):
            raise RequestError("Shortcut not confirmed. Try again and press Super+Shift+F11 when prompted.")
        if "first capture sent no frame" in stdout.splitlines():
            raise RequestError("Freefall could not capture the selected screen or window. Share it and try again.")
        failure = prompt.command_failure(stdout)
        if input_guard_interrupted(stdout):
            raise RequestInterrupted(
                failure or "Freefall stopped when the selected control or its safety state changed."
            )
        if failure:
            raise RequestError(failure)
        if proc.returncode:
            raise _screen_run_failure(
                remembered=remembered, portal=portal_status, stop=stop_status, private=bool(private), stdout=stdout
            )
        answer = prompt.answer_text(stdout)
        summary = prompt.command_summary(stdout, bool(private))
        if not answer and summary == "Freefall returned no answer or commands.":
            raise _screen_run_failure(
                remembered=remembered, portal=portal_status, stop=stop_status, private=bool(private), stdout=stdout
            )
        return answer or summary
    finally:
        try:
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        finally:
            try:
                brain.stop()
            finally:
                if input_active:
                    input_event("input_end")


def grounded_intent(intent: str) -> str:
    """Recognize confined requests after the caller's normal safety checks."""
    clean = intent.rstrip(" .!?")
    if MARKED_CHOICE.fullmatch(clean):
        return "action"
    if SEMANTIC_QUOTED.search(clean):
        return ""
    if GROUNDED_QUESTION.fullmatch(clean):
        return "screen"
    if is_current_action(clean) or GROUNDED_ACTION.fullmatch(clean):
        return "action"
    return ""


def infer_route(
    text: str, *, screen_context: bool, unresolved_navigation: bool = False
) -> tuple[str, tuple[int, str] | None]:
    launch_mode = launch_authority(text)
    if launch_mode == "hold":
        raise RequestError("Say one application to open when you're ready.")
    if launch_mode == "text":
        return "text", None
    request = normalize_leading_scope(normalize_spoken(text))
    if prompt.local_backend() and (LOCAL_SMALLTALK.fullmatch(request) or LOCAL_PERSONALITY.fullmatch(request)):
        return "text", None
    app = semantic_app(request)
    scoped = SCOPED_APP.fullmatch(request)
    intent = normalize_spoken(scoped[2]) if scoped else request
    if app and not scoped:
        intent = re.sub(rf"^in (?:the )?{re.escape(app)}(?: app)?\s+", "", intent, flags=re.I)
        intent = normalize_spoken(intent)
    unquoted_intent = SEMANTIC_QUOTED_CONTENT.sub(" ", intent)
    contextual = SEMANTIC_REFERENCE.search(unquoted_intent) is not None
    informational = (
        SEMANTIC_INFORMATION.match(intent) is not None
        or SEMANTIC_CONTENT.match(intent) is not None
        or (not contextual and re.match(r"^give me\b", intent, re.I) is not None)
        or SEMANTIC_QUOTED.search(request) is not None
    )
    # A parallel pair of visual modifiers can describe one collection. Every
    # other conjunction remains ambiguous and must be handled separately.
    single_intent = COORDINATED_MODIFIERS.sub(r"\1 \2", intent)
    shortcut = grounded_intent(intent) if prompt.local_backend() and not unresolved_navigation else ""
    if informational and not contextual and shortcut != "screen":
        return "text", None
    unsafe = (
        BLOCKED_ACTION.search(request)
        or SEMANTIC_BLOCKED_APP.search(request)
        or (UNSUPPORTED_ACTION.match(intent) and not unresolved_navigation)
        or SEMANTIC_UNSAFE.search(request)
        or normalize_dictation(intent) is not None
        or has_compound_dictation(intent)
        or multiple_actions(single_intent)
        or re.search(r"\b(?:and|then|also)\b", single_intent, re.I)
    )
    if unsafe:
        # Ordinary explanations about restricted topics can still use text chat.
        if informational:
            return "text", None
        raise RequestError("Say one reversible app action at a time, or ask a text question.")

    ensure_openai_consent()
    try:
        target = semantic_target(app) if app and app.casefold() not in CURRENT else semantic_target()
    except RequestError:
        target = None
    decision = shortcut
    if not decision:
        emit("status", "Working out how to help")
        try:
            decision = asyncio.run(understand.decide(text, screen_context=screen_context))
        except Exception:
            # Provider failures and response bodies must never expose private details.
            raise RequestError(
                "The local model is unavailable. Check the local model server."
                if prompt.local_backend()
                else "Freefall couldn't understand that request. Try naming the visible app or asking a text question."
            ) from None
    if type(decision) is not str or decision not in {"action", "screen", "text", "clarify"}:
        raise RequestError(
            "Freefall couldn't understand that request. Try naming the visible app or asking a text question."
        )
    if unresolved_navigation and decision != "action":
        raise RequestError(
            "I couldn't identify a safe action in the current app. Focus the intended control and ask again."
        )
    if decision == "text":
        return "text", None
    if decision == "clarify" or (
        decision == "action" and informational and not MARKED_CHOICE.fullmatch(intent.rstrip(" .!?"))
    ):
        raise RequestError("Please say what you want Freefall to do in the focused app or ask a text question.")
    if decision == "screen" and not (contextual or shortcut == "screen"):
        raise RequestError("Please say what you want Freefall to look at on your screen.")
    if target is None:
        raise RequestError("Focus a visible application and ask again.")
    recheck_semantic_target(target)
    return decision, target


def activated_goal(text: str, candidate: tuple[str, str, str]) -> str:
    """Preflight one in-app goal before changing focus, then bind the actual window."""
    verb, app, goal = candidate
    normalized_goal = normalize_spoken(goal)
    single_goal = COORDINATED_MODIFIERS.sub(r"\1 \2", normalized_goal)
    qualified_app = semantic_app(goal)
    if (
        app in CURRENT
        or app in local_actions.SITES
        or app in {"browser", "web browser"}
        or not local_actions.canonical_app_name(app)
        or BLOCKED_APP.search(app)
        or BLOCKED_ACTION.search(text)
        or SEMANTIC_UNSAFE.search(text)
        or SEMANTIC_BLOCKED_APP.search(goal)
        or UNSUPPORTED_ACTION.match(normalized_goal)
        or (
            re.match(r"^(?:switch to|focus|bring up)\b", normalized_goal, re.I)
            and not is_current_action(normalized_goal)
        )
        or normalize_dictation(goal) is not None
        or has_compound_dictation(text)
        or multiple_actions(single_goal)
        or re.search(r"\b(?:and|then|also)\b", single_goal, re.I)
        or re.search(
            r"\b(?:switch to|focus|launch|open)\s+(?:the )?(?:app|application|browser|window|program)\b",
            goal,
            re.I,
        )
        or (qualified_app and qualified_app.casefold() not in CURRENT | {app})
    ):
        raise RequestError("Say one reversible action in the requested application.")

    ensure_openai_consent()
    local = prompt.local_backend()
    decision = grounded_intent(normalized_goal) if local else ""
    if not decision:
        emit("status", "Working out how to help in the app")
        try:
            if local:
                decision = asyncio.run(understand.decide(goal, screen_context=False, selected_app=app))
            else:
                decision = asyncio.run(understand.decide(goal, screen_context=False))
        except Exception:
            raise RequestError(
                "The local model is unavailable. Check the local model server."
                if local
                else "Freefall couldn't understand that app goal."
            ) from None
    if type(decision) is not str or decision not in {"action", "screen"}:
        raise RequestError("Say what to change or inspect in the requested app.")
    if (
        decision == "action"
        and (SEMANTIC_INFORMATION.match(goal) or SEMANTIC_CONTENT.match(goal) or SEMANTIC_QUOTED.search(goal))
        and not (local and MARKED_CHOICE.fullmatch(normalized_goal.rstrip(" .!?")))
    ):
        raise RequestError("Say what to change in the requested app.")

    target = activate_target(app, allow_launch=verb in app_goal.OPEN_VERBS)
    private = f"pid:{target[0]}" if decision == "action" else ""
    return ask_screen(goal, private, inferred_target=target)


def main(*, acknowledge_input: bool = False) -> int:
    unresolved_declined = False
    gate_token = None
    try:
        try:
            prompt.assistant_backend()
        except ValueError as exc:
            raise RequestError(str(exc)) from None
        raw = json.loads(sys.stdin.readline(16384))
        text = raw.get("text") if isinstance(raw, dict) else None
        if not isinstance(text, str) or not (text := text.strip()) or len(text) > 4000:
            raise RequestError("No usable request was heard.")
        input_gate = raw.get("input_gate", False)
        if type(input_gate) is not bool or input_gate != acknowledge_input:
            raise RequestError("Invalid desktop input channel.")
        if input_gate:
            gate_token = INPUT_GATE.set(InputGate(emit, sys.stdin, enabled=True))
        screen_context = raw.get("screen_context", False)
        if type(screen_context) is not bool:
            raise RequestError("Invalid screen context.")
        personal = raw.get("personal", False)
        if type(personal) is not bool:
            raise RequestError("Invalid personal assistant context.")
        unresolved_navigation = raw.get("unresolved_navigation", False)
        if type(unresolved_navigation) is not bool:
            raise RequestError("Invalid unresolved app navigation.")
        if normalize_dictation(text) is not None or has_compound_dictation(text):
            raise RequestError("Dictation must be a separate local command.")
        launch_mode = launch_authority(text)
        if launch_mode == "hold":
            raise RequestError("Say one application to open when you're ready.")
        read_only = launch_mode == "text"
        if read_only and (
            unresolved_navigation or any(key in raw for key in ("spotify_target", "youtube_target", "youtube_watch_id"))
        ):
            raise RequestError("An app question cannot request desktop input.")
        spotify_target = None
        if "spotify_target" in raw:
            identity = raw["spotify_target"]
            if (
                not isinstance(identity, list)
                or not valid_spotify_target(tuple(identity))
                or not playlists.VISIBLE_REQUEST.fullmatch(text)
                or "youtube_target" in raw
                or "youtube_watch_id" in raw
                or unresolved_navigation
            ):
                raise RequestError("Invalid Spotify window target.")
            spotify_target = tuple(identity)
        candidate = None if read_only else app_goal.split_goal(text)
        if candidate and not unresolved_navigation:
            if "youtube_target" in raw or "youtube_watch_id" in raw:
                raise RequestError("Invalid combined application target.")
            answer = activated_goal(text, candidate)
            emit("done", answer, screen_context=True)
            return 0
        calculator = None if unresolved_navigation or read_only else verified_calculator_request(text)
        if calculator is not None:
            mode, app = "action", "Calculator"
        elif unresolved_navigation:
            unresolved_declined = True
            if not local_actions.valid_unresolved_navigation(text):
                raise RequestError("Invalid unresolved app navigation.")
            mode, app = "text", ""
        else:
            mode, app = route(text, screen_context=screen_context)
        if read_only and mode not in {"text", "screen"}:
            raise RequestError("Ask a screen question separately from the action.")
        ordinal = YOUTUBE_ORDINAL_REQUEST.fullmatch(normalize_spoken(text)) is not None
        player = YOUTUBE_PLAYER_REQUEST.fullmatch(normalize_spoken(text)) is not None
        youtube_watch_id = raw.get("youtube_watch_id")
        if player:
            if not isinstance(youtube_watch_id, str) or not YOUTUBE_WATCH_ID.fullmatch(youtube_watch_id):
                raise RequestError("Invalid YouTube window target.")
        elif "youtube_watch_id" in raw:
            raise RequestError("Invalid YouTube window target.")
        youtube_target = None
        if "youtube_target" in raw:
            key = raw["youtube_target"]
            if (
                not isinstance(key, list)
                or len(key) != 2
                or type(key[0]) is not int
                or key[0] <= 1
                or not isinstance(key[1], str)
                or not re.fullmatch(r"0x[0-9a-fA-F]+", key[1])
                or mode != "action"
                or normalized(app) != "youtube"
                or not (ordinal or player)
            ):
                raise RequestError("Invalid YouTube window target.")
            youtube_target = (key[0], key[1])
        elif ordinal or player:
            raise RequestError("Invalid YouTube window target.")
        previous = None
        local_chat = (
            prompt.local_backend()
            and mode == "text"
            and not app
            and not candidate
            and not screen_context
            and not unresolved_navigation
            and youtube_target is None
            and youtube_watch_id is None
            and not text_has_app_target(normalize_spoken(text))
        )
        if local_chat:
            previous = conversation.clean_turn(raw.get("conversation"))
        inferred_target = None
        if mode == "text" and not read_only and not (previous is not None and conversation.text_followup(text)):
            mode, inferred_target = infer_route(
                text, screen_context=screen_context, unresolved_navigation=unresolved_navigation
            )
        if unresolved_navigation and (mode != "action" or inferred_target is None):
            raise RequestError("I couldn't identify a safe action in the current app.")
        if spotify_target is not None:
            recheck_semantic_target(spotify_target, "Spotify")
            answer = ask_screen(
                text, f"pid:{spotify_target[0]}", inferred_target=spotify_target, inferred_app="Spotify"
            )
        elif calculator is not None:
            request, target = calculator
            answer = ask_screen(request, f"pid:{target[0]}", inferred_target=target, inferred_app="Calculator")
        elif inferred_target is not None:
            unresolved_declined = False
            private = f"pid:{inferred_target[0]}" if mode == "action" else ""
            options = {"inferred_target": inferred_target}
            inferred_app = semantic_app(normalize_spoken(text)) if private else ""
            if youtube_scope(inferred_app):
                options["inferred_app"] = inferred_app
            answer = ask_screen(text, private, **options)
        elif mode == "text":
            emit("status", "Thinking it through" if prompt.local_backend() else "Asking ChatGPT")
            options = {}
            if __name__ == "__main__" and prompt.local_backend():

                def show_preview(snippet):
                    emit("status", snippet, "Drafting a local reply")

                options["on_preview"] = show_preview
            if previous is not None:
                options["previous"] = previous
            if local_chat and personal:
                options["personal"] = True
            answer = asyncio.run(ask_text(text, **options))
        elif mode == "screen":
            answer = ask_screen(text)
        elif mode == "open_action":
            sequence = OPEN_SEQUENCE.fullmatch(normalize_spoken(text))
            # Share only the task belonging to the newly verified app window.
            target = activate_target(app, allow_launch=True)
            answer = ask_screen(sequence[2], f"pid:{target[0]}", inferred_target=target, inferred_app=app)
        elif youtube_target is not None:
            private = active_target(app, youtube_target=youtube_target)
            if player:
                answer = ask_screen(text, private, youtube_target=youtube_target, youtube_watch_id=youtube_watch_id)
            else:
                answer = ask_screen(text, private, youtube_target=youtube_target)
        else:
            target = semantic_target(app)
            answer = ask_screen(text, f"pid:{target[0]}", inferred_target=target, inferred_app=app)
        if mode == "text":
            if local_chat:
                emit("done", answer, local_chat=True)
            else:
                emit("done", answer)
        else:
            emit("done", answer, screen_context=True)
        return 0
    except (RequestInterrupted, InputInterrupted) as exc:
        emit("error", str(exc), interrupted=True)
    except ScreenRunError as exc:
        emit("error", str(exc), exc.detail, unresolved_navigation_declined=unresolved_declined)
    except RequestError as exc:
        emit("error", str(exc), unresolved_navigation_declined=unresolved_declined)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        # Provider exceptions can contain remote responses or user content.
        # Never disclose those in the service's logs or diagnostic output.
        emit(
            "error",
            "Freefall could not finish that request. Check the connection and try again.",
            unresolved_navigation_declined=unresolved_declined,
        )
    finally:
        if gate_token is not None:
            INPUT_GATE.reset(gate_token)
    return 1


if __name__ == "__main__":

    def stop_request(signum, frame):
        # Run the client's and brain's existing finally blocks on cancellation,
        # including cleanup of the owned brain's local control socket.
        raise RequestInterrupted("Stopped.")

    signal.signal(signal.SIGTERM, stop_request)
    acknowledge_input = sys.argv[1:] == ["--input-gate"]
    if acknowledge_input:
        sys.stdout.buffer.write(INPUT_READY)
        sys.stdout.buffer.flush()
    sys.exit(main(acknowledge_input=acknowledge_input))
