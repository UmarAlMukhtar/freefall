"""Route explicit YouTube playback commands to bounded local actions."""

import os
import re
import time

import local_actions
import youtube_channels
import youtube_view

ORDINALS = {"first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3}
CHANNELS = {
    "linus": "LinusTechTips",
    "linus tech tips": "LinusTechTips",
    "linux tech tips": "LinusTechTips",
    "linnestack tips": "LinusTechTips",
    "line us tech tips": "LinusTechTips",
    "lina's tech tips": "LinusTechTips",
    "lina’s tech tips": "LinusTechTips",
    "linustechtips": "LinusTechTips",
    "ltt": "LinusTechTips",
}
SEPARATOR = r"(?:[,.]?\s+and(?:\s+then)?|[,.]?\s+then|[,.])\s+"
OPEN = r"(?:open(?: up)?|launch|start|go to|visit) (?:the )?youtube(?: app)?"
OPEN_BROWSER = r"(?:open(?: up)?|launch|start) (?:(?:a|my|the) )?(?:default )?(?:web )?browser" + SEPARATOR
ORDINAL = "|".join(ORDINALS)
ORDINAL_VERB = r"(?:play|watch|open|click(?: on)?)"
PLAY_ORDINAL = (
    rf"({ORDINAL_VERB}) (?:the )?({ORDINAL})(?: visible)? "
    r"(video|upload|result|one)(?: on (?:my|the) screen)?"
)
WATCH_VERBS = {"play", "watch"}
_COURTESY = r"(?:(?:please|now|just|go ahead and)[ ,:]+)+"
EXTRA_ACTION = re.compile(
    r"\b(?:and(?: then)?|then)\s+(?:open|launch|close|quit|play|watch|click|press|search|delete|type|send|start)\b",
    re.I,
)
LATEST = r"(?:latest|newest|most recent|most recently uploaded)"
MEDIA = r"(?:video|upload|episode)"
PLAY_LATEST = r"(?:play|watch)"
CLARIFY_CHANNEL = "Which YouTube channel did you mean?"
CHANNEL_DETAIL = "Say the channel’s @handle, or say “The channel I meant is…” followed by its name."
_HANDLE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{1,28}[A-Za-z0-9]")
_GENERIC_CHANNEL = re.compile(
    r"^(?:(?:the |a |an |some )?(?:channel|unknown channel|other channel|another channel|video|upload|episode|"
    r"new video|anything|something|someone|linux)|(?:my |your |that |this )(?:channel|video)|"
    r"(?:channel|video) (?:here|there)|any channel)$",
    re.I,
)
_UNSAFE = re.compile(
    r"\b(?:delete|erase|remove|wipe|format|send|publish|purchase|pay|transfer|approve|"
    r"authorize|install|password|passphrase|passcode|credentials?|secret|token|sudo|"
    r"close|quit|reboot|shutdown|uninstall|execute|script|command|private key|credit card)\b",
    re.I,
)
_REPLY_COMMAND = re.compile(
    r"^(?:what|when|where|which|who|why|how|do|does|did|can|could|would|will|please|"
    r"make|set|turn|pause|resume|stop|cancel|skip|next|previous|change|focus|switch|"
    r"tell|show|give|explain|calculate|wait|yes|no|thanks|thank you|never mind|nevermind|"
    r"search|open|play|watch|type|dictate|write|read|find|start|launch|mute|unmute|go|"
    r"scroll|take|hide|zoom|maximize|minimize|restore|move|resize|click|press|select|"
    r"choose|look|listen|enable|disable|remember|forget|good morning|good afternoon|good evening|"
    r"call|phone|text|email|reply|message|book|reserve|buy|order|check|clear|reset|schedule|"
    r"add|edit|copy|paste|print|download|upload|share|export|import|run|execute|connect|disconnect|"
    r"record|transcribe|translate|remind|report|increase|decrease|navigate|locate|visit|browse|activate|"
    r"hello|hi|hey|goodbye|i|my|me|you|your|we|our|he|she|they|their|this|that)\b",
    re.I,
)


def known_channel(name: str) -> str | None:
    """Resolve canonical seeded handles and narrowly supported phonetic matches."""
    if name.startswith("@"):
        handle = name[1:]
        return handle if _HANDLE.fullmatch(handle) else None
    if name in CHANNELS:
        return CHANNELS[name]
    resolved = youtube_channels.resolve(name, CHANNELS)
    if not resolved:
        return None
    handle = resolved.removeprefix("@")
    return next((seed for seed in CHANNELS.values() if seed.casefold() == handle.casefold()), None)


def latest_channel(name: str, *, youtube_named: bool) -> tuple | None:
    name = name.removeprefix("the ").removesuffix("'s").removesuffix("’s").removesuffix("'").removesuffix("’")
    if not name or _GENERIC_CHANNEL.fullmatch(name):
        return "clarify", "", 1, False
    from chat_history import _clean_text

    if _UNSAFE.search(name) or EXTRA_ACTION.search(name) or not _clean_text(name):
        return "unsupported", "", 1, False
    safe = youtube_channels.safe_name(name)
    if not safe:
        return "unsupported", "", 1, False
    if channel := known_channel(safe):
        return "latest", channel, 1, False
    if safe.startswith("@"):
        return "unsupported", "", 1, False
    if youtube_named:
        # A qualified media description or multiple named channels cannot
        # establish a unique channel before we inspect the current listing.
        if (
            _REPLY_COMMAND.match(safe)
            or re.search(r"\b(?:and|or|then|but|also)\b", safe)
            or re.search(r"\b(?:parody|reaction|compilation|remix|clip|trailer)$", safe)
        ):
            return "clarify", "", 1, False
        return "discover", safe, 1, False
    return "clarify", "", 1, False


_REPLY_MARKER = re.compile(
    r"^(?:no[, ]+)?(?:(?:i (?:said|meant))|"
    r"(?:(?:the )?channel(?: i (?:meant|mean))? is))\b[ ,:]+",
    re.I,
)
_REPLY_NAME = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*(?: [^\W_]+(?:['’-][^\W_]+)*){0,5}")
_NAME_CONNECTORS = {"of", "the", "and", "with", "by", "for", "in"}
# Explicit corrections must still be a name rather than a personal
# statement, a pronoun reference, or a request about somebody else.
_REPLY_STATEMENT = re.compile(
    r"\b(?:his|her|hers|their|theirs|its|mine|yours|ours|my|your|our|i|me|you|we|he|she|they|"
    r"someone|somebody|something|anyone|anybody|anything|nobody|nothing|everyone|everybody|everything|"
    r"is|are|was|were|am|has|have|had|will|would|can|could|should|must|"
    r"likes?|loves?|hates?|prefers?|needs?|wants?|lives?|works?|studies|learns?|"
    r"tastes?|smells?|looks?|seems?|starts?|ends?|arrives?|leaves?)\b",
    re.I,
)


def channel_reply(text):
    """Accept a known alias, an explicit handle, or a marked channel name.

    Unmarked unknown speech returns to ordinary routing. Marked corrections
    must still be safe name phrases rather than actions, personal statements,
    or pronoun references.
    """
    if not isinstance(text, str) or not text.isprintable() or len(text) > 115 or "?" in text:
        return None
    # The history scrubber is a pure validator. Do not read or write history.
    from chat_history import _clean_text

    if not _clean_text(text):
        return None
    value = " ".join(text.strip().split()).rstrip(" .!")
    value = re.sub(r"[, ]+please$", "", value, flags=re.I).strip()
    marker = _REPLY_MARKER.match(value)
    if marker:
        value = value[marker.end() :].strip()
    value = re.sub(r"^at\s+(?=[A-Za-z0-9])", "@", value, flags=re.I)
    safe = youtube_channels.safe_name(value)
    if not safe or _GENERIC_CHANNEL.fullmatch(safe):
        return None
    if handle := known_channel(safe):
        if _HANDLE.fullmatch(handle):
            return f"Play the latest video from @{handle.casefold()} on YouTube"
        return None
    # Unknown unmarked phrases are ordinary assistant input. A clear channel
    # label can contain lower-case names; a bare correction must look like a
    # proper title before it can introduce a new external query.
    if marker is None or not _REPLY_NAME.fullmatch(value):
        return None
    if not _clean_text(value) or _REPLY_COMMAND.match(safe) or _UNSAFE.search(safe) or _REPLY_STATEMENT.search(safe):
        return None
    if safe in local_actions.APP_ALIASES or re.search(
        r"\b(?:or|then|but|also|my|your|our|i|me|you|is|are|was|were|am|has|have|had|"
        r"will|would|can|could|should|must|conversation(?:s)?|video|episode|latest|newest)\b",
        safe,
        re.I,
    ):
        return None
    explicit_label = bool(re.search(r"\bchannel\b", marker.group(), re.I))
    if not explicit_label and any(
        word.casefold() not in _NAME_CONNECTORS and not word[:1].isupper() for word in value.split()
    ):
        return None
    return f"Play the latest video from {safe} on YouTube"


VIEW_SUBJECT = r"(?:it|this(?: video)?|(?:the )?video|(?:the )?player)"
VIEW_MODES = {
    "fullscreen": r"full ?screen(?: mode)?",
    "theater": r"(?:theater|theatre|cinema)(?: mode| view)?",
}
VIEW_LABELS = {
    ("fullscreen", True): "Full screen",
    ("fullscreen", False): "Exit full screen",
    ("theater", True): "Theater mode",
    ("theater", False): "Default view",
}


def player_view_text(text):
    value = local_actions.clean(text)
    courtesy = r"^(?:(?:please|now)[ ,:]+)+"
    value = re.sub(courtesy, "", value)
    value = re.sub(r"(?:[ ,]+(?:please|now))+$", "", value)
    qualifier = r"(?:in|on) (?:the )?you ?tube(?: app(?:lication)?| window)?"
    prefix = re.match(rf"^{qualifier}(?:\s*[,:]\s*|\s+)", value)
    if prefix:
        value = re.sub(courtesy, "", value[prefix.end() :])
    suffix = re.search(rf" {qualifier}$", value)
    if suffix:
        value = value[: suffix.start()]
    return value, bool(prefix or suffix)


def player_view_request(text):
    """Parse one complete player display request, without matching other app windows."""
    if not isinstance(text, str):
        return None
    if "?" in text.rstrip().rstrip("?"):
        return None
    value, _ = player_view_text(text)
    value = re.sub(r"\bfull[-–]screen\b", "full screen", value)
    if text.rstrip().endswith("?") and not re.match(
        r"(?:make|enter|go|switch|turn|put|click|exit|leave|take|return)\b", value
    ):
        return None
    normal_view = r"(?:normal|default) (?:view|mode)"
    if re.fullmatch(
        rf"(?:(?:(?:switch|return|go back) to|back to) (?:the )?|(?:click(?: on)? )?(?:the )?){normal_view}(?: button)?",
        value,
    ):
        return "theater", False
    for mode, name in VIEW_MODES.items():
        if re.fullmatch(
            rf"(?:{name}|make (?:{VIEW_SUBJECT} )?{name}|(?:enter|go(?: into| to)?|switch to|turn on) (?:the )?{name}|"
            rf"put {VIEW_SUBJECT} in {name}|click(?: on)? (?:the )?{name}(?: button)?)",
            value,
        ):
            return mode, True
        if re.fullmatch(
            rf"(?:(?:exit|leave|go out of|turn off) {name}|take {VIEW_SUBJECT} out of {name}|"
            rf"click(?: on)? (?:the )?exit {name}(?: button)?)",
            value,
        ):
            return mode, False
    return None


def intent(text):
    value = re.sub(r"\byou tube\b", "youtube", local_actions.clean(text))
    value = re.sub(rf"^{_COURTESY}", "", value)
    value = re.sub(r"[, ]+please$", "", value)
    browser = re.match(OPEN_BROWSER, value)
    if browser:
        rest = re.sub(rf"^{_COURTESY}", "", value[browser.end() :])
        if re.match(OPEN + SEPARATOR, rest) or re.search(r"(?:^| )(?:on|in) youtube(?: app)?(?:$|[,:])", rest):
            value = rest
        else:
            browser = None
    opened = re.match(OPEN + SEPARATOR, value)
    if opened:
        value = re.sub(rf"^{_COURTESY}", "", value[opened.end() :])
    youtube_named = bool(opened or re.search(r"\byoutube\b", value))
    value = re.sub(r"^(?:on|in) youtube(?: app)?(?:[,:] ?| )", "", value)
    value = re.sub(r" (?:on|in) youtube(?: app)?$", "", value)
    match = re.fullmatch(PLAY_ORDINAL, value)
    if match:
        verb, ordinal, subject = match.groups()
        context = "open" if opened or browser else ""
        if not youtube_named and verb not in WATCH_VERBS and subject != "video":
            context = "contextual"
        return "visible", context, ORDINALS[ordinal], verb not in WATCH_VERBS
    match = re.fullmatch(
        rf"(?:search(?: youtube)? (?:for )?)(.{{1,250}}?){SEPARATOR}{PLAY_ORDINAL}",
        value,
    )
    if match and youtube_named and not EXTRA_ACTION.search(match[1]) and not _UNSAFE.search(match[1]):
        return "search", match[1].removesuffix(" on youtube"), ORDINALS[match[3]], match[2] not in WATCH_VERBS
    match = re.fullmatch(
        rf"{PLAY_LATEST} (?:the )?{LATEST} (?:(?:{MEDIA} )?(?:from|by|of|on) (.+)|(.+?)(?: {MEDIA})?)",
        value,
    )
    if not match:
        match = re.fullmatch(rf"{PLAY_LATEST} (?:the )?(.+?) {LATEST}(?: {MEDIA})?", value)
    if match:
        name = next(group for group in match.groups() if group is not None)
        return latest_channel(name, youtube_named=youtube_named)
    if re.fullmatch(rf"{PLAY_LATEST} (?:the )?{LATEST}(?: {MEDIA})?", value):
        return "clarify", "", 1, False
    if youtube_named:
        match = re.fullmatch(r"play (.{1,250})", value)
        if (
            match
            and not EXTRA_ACTION.search(match[1])
            and not _UNSAFE.search(match[1])
            and not re.search(rf"\b(?:{LATEST}|{ORDINAL}|then)\b", match[1])
        ):
            return "search", match[1], 1, False
        if re.match(r"play\b", value) or (opened and re.search(r"\b(?:play|watch|resume)\b", value)):
            return "unsupported", "", 1, False
        if re.match(r"(?:open|launch|start|search|watch|resume)\b", value) and re.search(
            r"\b(?:play|watch|resume)\b", value
        ):
            return "unsupported", "", 1, False
    return None


def hyprland_session():
    return bool(
        os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
        or "hyprland" in os.environ.get("XDG_CURRENT_DESKTOP", "").casefold()
    )


def same_youtube(focus, *, channel=None, search=None):
    if focus is None and hyprland_session():
        return False
    if youtube_view.focus_key() != focus:
        return False
    if channel or search:
        verified = youtube_view.listing_matches(channel=channel, search=search)
    else:
        verified = youtube_view.foreground_youtube()
    return verified and youtube_view.focus_key() == focus


def set_player_view(text, request, report, hosted):
    mode, enabled = request
    focus = youtube_view.focus_key()
    anchor = youtube_view.page_key(focus) if focus is not None else None
    if focus is None or (anchor is None and not same_youtube(focus)):
        _, explicit = player_view_text(text)
        if explicit:
            report("error", "Focus the YouTube video and try again.")
            return True
        return False
    if anchor is None and hyprland_session():
        report("error", "Could not verify the active YouTube tab.", "Focus the video and try again.")
        return True
    video_id = youtube_view.binding_watch_id(anchor) if anchor is not None else youtube_view.current_watch_id()
    if not isinstance(video_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        report("error", "Open a YouTube video before changing its display mode.")
        return True
    label = VIEW_LABELS[request]
    if anchor is None and (not same_youtube(focus) or youtube_view.current_watch_id() != video_id):
        report("error", "The active YouTube video changed. Try again from YouTube.")
        return True

    def report_state(already=False):
        if mode == "fullscreen":
            state = "in full screen" if enabled else "out of full screen"
        else:
            state = "in theater mode" if enabled else "in default view"
        report("done", f"YouTube is {'already ' if already else 'now '}{state}.")

    binding = {"expected_page": anchor} if anchor is not None else {}
    outcome = youtube_view.set_player_view(mode, enabled, focus=focus, video_id=video_id, **binding)
    if outcome in {"changed", "already"}:
        report_state(already=outcome == "already")
        return True
    if outcome != "unavailable":
        if outcome == "blocked":
            report(
                "error", "Could not safely change the YouTube video display.", "Close any dialog or ad and try again."
            )
        else:
            report("error", "Could not confirm the YouTube video display changed.")
        return True

    def view_state():
        if anchor is not None:
            current = youtube_view.page_key(focus)
            if (
                current is None
                or youtube_view.binding_watch_id(current) != video_id
                or not youtube_view.same_tab(anchor, current)
            ):
                return None
        elif not same_youtube(focus) or youtube_view.current_watch_id() != video_id:
            return None
        return youtube_view.player_view_state(mode, focus=focus, video_id=video_id)

    # The visible label is a state-dependent toggle. Only a proven opposite
    # state may authorize one fallback click.
    before_state = view_state()
    if before_state is enabled:
        report_state(already=True)
        return True
    if type(before_state) is not bool:
        report("error", "Could not verify the YouTube video display state.", "Use the player button directly.")
        return True
    report("status", f"Finding the {label} button in YouTube.", "Allow the window picker if prompted.")

    def callback(event, message, detail=""):
        if event != "done":
            report(event, message, detail)
            return
        for attempt in range(3):
            if attempt:
                time.sleep(0.25)
            if youtube_view.focus_key() != focus:
                break
            if view_state() is enabled:
                report_state()
                return
        report("error", "Could not confirm the YouTube video display changed.")

    guards = {"youtube_guard": lambda: youtube_view.page_key(focus) == anchor} if anchor is not None else {}
    hosted(
        f"In YouTube, click the {label} button on the video player",
        callback,
        youtube_target=focus,
        youtube_watch_id=video_id,
        **guards,
    )
    return True


def wait_opened_youtube(*, channel=None, search=None):
    # A requested listing may open in a regular browser tab. Establish its
    # target only once the exact listing is exposed in the active browser.
    deadline = time.monotonic() + 6
    for attempt in range(10):
        if attempt:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.5)
        focus = youtube_view.focus_key()
        if same_youtube(focus, channel=channel, search=search):
            return True, focus
    return False, None


def report_clicked(result, focus, report, *, navigation_only=False):
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or not isinstance(result[0], str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{11}", result[0])
    ):
        report("error", "Could not confirm the requested YouTube video was selected.")
        return
    video_id, title = result
    title = "".join(char for char in title if char.isprintable()).strip()[:100] if isinstance(title, str) else ""
    label = f"“{title}”" if title else "the requested YouTube video"
    if navigation_only:
        report("status", f"Opening {label}.")
        if youtube_view.confirm_clicked_navigation(video_id, focus=focus, timeout=10):
            report("done", f"Opened {label}.")
        else:
            report("error", f"Could not confirm that {label} opened.")
        return
    report("status", f"Starting playback of {label}.")
    if youtube_view.confirm_clicked_video(video_id, focus=focus, timeout=10, allow_resume=True):
        report("done", f"Started playback of {label}.")
    else:
        report(
            "error",
            f"Requested playback of {label}.",
            "Playback could not be confirmed. Press Play in YouTube if needed.",
        )


def visible_playback(
    index, original_focus, report, hosted, *, channel=None, search=None, newly_opened=False, navigation_only=False
):
    # Keep the same browser while accessibility becomes available. An
    # attempted click is terminal, even if playback cannot be confirmed.
    focus = original_focus
    require_page = hyprland_session()
    verified = False
    loading_channel = bool(channel and newly_opened)
    started = time.monotonic()
    wait_for_cards = newly_opened
    deadline = started + (8 if wait_for_cards else 3)
    # The browser title and document may appear before the video cards and
    # channel sort settle. Extend only the pre-selection retry window.
    anchor = None
    pending_tab = None
    backoff = (0.2, 0.35, 0.5, 0.65, 0.8)
    for attempt in range(15):
        if attempt:
            if attempt >= 3 and not wait_for_cards:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            delay = backoff[min(attempt - 1, len(backoff) - 1)] if wait_for_cards else 0.25
            time.sleep(min(remaining, delay))
            if wait_for_cards and time.monotonic() >= deadline:
                break
        if (focus is None and require_page) or youtube_view.focus_key() != focus:
            report("error", "The YouTube window lost focus. Try again from YouTube.")
            return
        page = youtube_view.page_key(focus)
        route_matches = (
            youtube_view.binding_matches(page, channel=channel, search=search)
            if page is not None
            else same_youtube(focus, channel=channel, search=search)
        )
        if not route_matches:
            if verified or loading_channel:
                report("error", "The active page changed. Focus YouTube and try again.")
                return
            continue
        if anchor is not None and page != anchor:
            report("error", "The active page changed. Focus YouTube and try again.")
            return
        if pending_tab is not None and page is not None and (page.window, page.tab) != pending_tab:
            report("error", "The active page changed. Focus YouTube and try again.")
            return
        if anchor is None:
            anchor = page
        if anchor is None and require_page:
            # A recognizable window title can appear before renderer
            # accessibility. It cannot authorize input or a future tab.
            observed_tab = youtube_view.pending_tab_key(focus)
            if observed_tab is None or (pending_tab is not None and observed_tab != pending_tab):
                report("error", "Could not verify the active YouTube tab.", "Focus YouTube and try again.")
                return
            pending_tab = observed_tab
            wait_for_cards = True
            deadline = started + (8 if newly_opened else 3)
            continue
        verified = True
        binding = {"expected_page": anchor} if anchor is not None else {}
        try:
            result = youtube_view.click_visible_video(
                index=index, focus=focus, channel=channel, search=search, **binding
            )
        except youtube_view.ListingNotReady:
            if not loading_channel:
                report(
                    "error",
                    "I couldn’t verify Latest at the top of this channel.",
                    "Choose Latest and scroll to the top, then try again.",
                )
                return
            result = None
        except youtube_view.SelectionChanged:
            report("error", "The video selection could not be confirmed on the current page. Try again from YouTube.")
            return
        if result is not None:
            report_clicked(result, focus, report, navigation_only=navigation_only)
            return
        if not wait_for_cards and anchor is not None and youtube_view.listing_loading(anchor, focus=focus):
            wait_for_cards = True
            deadline = started + 8
        if anchor is None and not same_youtube(focus, channel=channel, search=search):
            report("error", "The active page changed. Focus YouTube and try again.")
            return
    if not verified or not same_youtube(focus, channel=channel, search=search):
        report("error", "Could not verify the active YouTube page.", "Focus the YouTube page and try again.")
        return
    ordinal = next(word for word, number in ORDINALS.items() if number == index)
    if (
        channel
        and anchor is not None
        and youtube_view.latest_card_visibility(channel=channel, focus=focus, expected_page=anchor) is False
    ):
        report(
            "error",
            "Latest is selected, but no full-length video card is visible.",
            "Make the browser window taller or maximize it, then try again.",
        )
        return
    if loading_channel:
        report(
            "error",
            "I couldn’t verify Latest at the top of this channel.",
            "Choose Latest and scroll to the top, then try again.",
        )
        return
    if channel or search:
        report(
            "error",
            "Could not identify the requested video in the YouTube listing.",
            f"Focus the requested listing and say “Click the {ordinal} video.”",
        )
        return
    if focus is None:
        report("error", "Could not identify the requested video in the accessible YouTube page.")
        return
    if require_page and anchor is None:
        report("error", "Could not verify the active YouTube tab.", "Focus YouTube and try again.")
        return
    before = youtube_view.current_watch_id()
    before_listing = before is None and youtube_view.listing_matches(channel=channel, search=search)
    if not same_youtube(focus, channel=channel, search=search) or (
        anchor is not None and youtube_view.page_key(focus) != anchor
    ):
        report("error", "The active page changed. Focus YouTube and try again.")
        return
    report("status", "Finding the video in your current YouTube window.", "Allow the window picker if prompted.")

    def callback(event, message, detail=""):
        if event != "done":
            report(event, message, detail)
            return
        deadline = time.monotonic() + 3
        for attempt in range(3):
            if attempt:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
            if youtube_view.focus_key() != focus:
                break
            if anchor is not None:
                current = youtube_view.page_key(focus)
                if current is None or not youtube_view.same_tab(anchor, current):
                    break
                video_id = youtube_view.binding_watch_id(current)
            else:
                current = None
                video_id = youtube_view.current_watch_id() if same_youtube(focus) else None
            if video_id:
                if video_id and video_id != before and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                    confirmation = {"expected_page": current} if current is not None else {}
                    if navigation_only:
                        confirmed = youtube_view.confirm_clicked_navigation(
                            video_id, focus=focus, timeout=10, **confirmation
                        )
                        result_message = "Opened a YouTube video."
                        failure_message = "Could not confirm that the requested YouTube video opened."
                    else:
                        confirmed = youtube_view.confirm_clicked_video(
                            video_id, focus=focus, timeout=10, allow_resume=False, **confirmation
                        )
                        result_message = "A YouTube video is playing."
                        failure_message = "Could not confirm playback of the requested YouTube video."
                    if confirmed:
                        if before or before_listing:
                            report(
                                "done",
                                result_message,
                                "Could not independently verify that it was the requested position.",
                            )
                        else:
                            report(
                                "error",
                                result_message,
                                "Could not independently confirm that the selection changed.",
                            )
                    else:
                        report("error", failure_message)
                    return
        report("error", "Could not confirm that the requested YouTube video was selected.")

    guards = {"youtube_guard": lambda: youtube_view.page_key(focus) == anchor} if anchor is not None else {}
    hosted(
        f"In YouTube, click the {ordinal} visible full-length video card in the main video grid "
        "counting row by row excluding ads or Shorts",
        callback,
        youtube_target=focus,
        **guards,
    )


def clarify_channel(report):
    report("clarify_channel", CLARIFY_CHANNEL, CHANNEL_DETAIL)


def resolve_visible_channel(name, pairs):
    """Distinguish ambiguity from absence without sending a second lookup."""
    result = youtube_channels.resolve(name, pairs)
    if result:
        handle = result.removeprefix("@")
        return (handle if _HANDLE.fullmatch(handle) else None), False
    matches = {match.casefold() for pair in pairs if (match := youtube_channels.resolve(name, [pair]))}
    return None, len(matches) > 1


def discover_channel(name: str, report):
    """Resolve the name using verified accessible channel cards, never videos."""
    focus = youtube_view.focus_key()
    if same_youtube(focus):
        pairs = youtube_view.visible_channels(focus=focus)
        if not same_youtube(focus):
            clarify_channel(report)
            return None
        handle, ambiguous = resolve_visible_channel(name, pairs)
        if ambiguous:
            clarify_channel(report)
            return None
        if handle:
            return handle, focus, None
    if youtube_view.focus_key() != focus:
        clarify_channel(report)
        return None
    answer = local_actions.search_youtube(name)
    if not answer.startswith("Opened"):
        clarify_channel(report)
        return None
    verified, focus = wait_opened_youtube(search=name)
    if not verified:
        clarify_channel(report)
        return None
    deadline = time.monotonic() + 4
    for attempt in range(4):
        if attempt:
            if time.monotonic() >= deadline:
                break
            time.sleep(0.4)
        if not same_youtube(focus, search=name):
            break
        pairs = youtube_view.visible_channels(focus=focus, search=name)
        if not same_youtube(focus, search=name):
            break
        handle, ambiguous = resolve_visible_channel(name, pairs)
        if ambiguous:
            break
        if handle:
            return handle, focus, name
    clarify_channel(report)
    return None


def perform(text, report, hosted):
    view = player_view_request(text)
    if view is not None:
        return set_player_view(text, view, report, hosted)
    request = intent(text)
    if request is None:
        return False
    kind, query, index, navigation_only = request
    if kind == "clarify":
        clarify_channel(report)
        return True
    if kind == "unsupported":
        report("error", "I couldn't identify the requested YouTube video.", "Try naming a video or channel.")
        return True
    discovery_search = None
    if kind == "discover":
        report("status", "Finding the requested YouTube channel.")
        discovery = discover_channel(query, report)
        if discovery is None:
            return True
        channel, focus, discovery_search = discovery
        if not same_youtube(focus, search=discovery_search):
            report("error", "The YouTube window changed. Try again from YouTube.")
            return True
        kind, query = "latest", channel
    else:
        focus = youtube_view.focus_key()
    if kind == "visible" and query == "contextual" and not same_youtube(focus):
        return False
    if kind == "latest":
        report("status", f"Looking for the latest video from @{query}.")
    else:
        report("status", "Finding the requested YouTube video.")
    newly_opened = False
    if kind in {"latest", "search"}:
        channel = query if kind == "latest" else None
        search = query if kind == "search" else None
        if not same_youtube(focus, channel=channel, search=search):
            in_place = "absent"
            if channel and focus is not None and same_youtube(focus, search=discovery_search):
                import youtube_navigation

                in_place = youtube_navigation.open_visible_channel(channel, focus=focus, search=discovery_search)
                if in_place == "opened":
                    if not same_youtube(focus, channel=channel):
                        report("error", "Could not verify the requested YouTube channel.")
                        return True
                    newly_opened = True
                elif in_place != "absent" or not same_youtube(focus, search=discovery_search):
                    report("error", "Could not safely navigate to the requested YouTube channel.")
                    return True
            if in_place == "absent":
                if youtube_view.focus_key() != focus:
                    report("error", "The active window changed. Try again from YouTube.")
                    return True
                answer = (
                    local_actions.open_youtube_channel(channel) if channel else local_actions.search_youtube(search)
                )
                if not answer.startswith("Opened"):
                    report("error", answer)
                    return True
                verified, focus = wait_opened_youtube(channel=channel, search=search)
                newly_opened = True
                if not verified:
                    report(
                        "error",
                        "Opened YouTube, but could not verify the requested page.",
                        "Check the current YouTube page and try again.",
                    )
                    return True
        visible_playback(
            index,
            focus,
            report,
            hosted,
            channel=channel,
            search=search,
            newly_opened=newly_opened,
            navigation_only=navigation_only,
        )
        return True
    if query == "open" and not same_youtube(focus):
        answer = local_actions.open_site("youtube")
        if not answer.startswith("Opened"):
            report("error", answer)
            return True
        verified, focus = wait_opened_youtube()
        newly_opened = True
        if not verified:
            report("error", "Could not verify the focused YouTube browser.", "Focus YouTube and try again.")
            return True
    visible_playback(index, focus, report, hosted, newly_opened=newly_opened, navigation_only=navigation_only)
    return True
