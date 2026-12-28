"""Insert explicitly dictated text into a focused editable control.

Run this module as a short-lived child with a command on stdin. It writes a
single JSON string (or null) on stdout. The standalone entry point uses AT-SPI.
"""

import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata

PREFIX = re.compile(r"^(?:type this |insert text |dictate |type )", re.IGNORECASE)
MAX_TEXT = 4000
MAX_APPS = 128
MAX_WINDOWS = 256
MAX_NODES = 1200
MAX_DEPTH = 40
UNAVAILABLE = "No active, supported text field was found. Focus a text field and try again."
UNSUPPORTED = "This field does not support Freefall text input."
PROTECTED = "The focused field is protected."
FOCUS_CHANGED = "The focused field changed. Try dictating again."
CONTENTS_CHANGED = "The field contents changed. Try dictating again."
CARET_CHANGED = "The text cursor moved. Try dictating again."
SELECTION_CHANGED = "Clear the text selection before dictating."
TOO_LONG = "That text is too long. Try a shorter dictation."
NATIVE_TOO_LONG = "This field needs shorter dictation. Try a shorter phrase."
FIELD_TOO_LONG = "That dictation could exceed the field's text limit. Try a shorter phrase."
REJECTED = "The field did not accept the dictated text."
CONTROL_CHARACTERS = "The dictated text contains unsupported control characters."
UNVERIFIED = "I couldn't verify the complete dictation. Check the field before trying again."
CARET_UNVERIFIED = "Text inserted. Check the text cursor before dictating again."
NATIVE_VERIFY_SECONDS = 0.45
DRAFT_READY_SECONDS = 0.35
SECURE_APP = re.compile(
    r"terminal|xterm|alacritty|kitty|konsole|foot|wezterm|tilix|"
    r"ghostty|tmux|gnome-console|com\.rastersoft\.terminator|"
    r"org\.gnome\.console|lockscreen|screen.?lock|greeter|polkit|"
    r"keyring|pass(word|phrase)?.?manager|keepass|bitwarden|1password|"
    r"pinentry|gnome-shell|freefall|hyprlock|swaylock|loginctl",
    re.IGNORECASE,
)
SECURE_VALUE = re.compile(
    r"pass(word|phrase)?|secret|protected|sensitive|credential|"
    r"otp|one-time|credit.card|card.number|security.code|api.key|"
    r"access.token|private.key",
    re.IGNORECASE,
)
FRAME_ROLES = ("ROLE_FRAME", "ROLE_WINDOW", "ROLE_DIALOG")
SECURE_IDENTITY = re.compile(
    r"password|passphrase|passcode|credential|secret|one[-_. ]?time|"
    r"authentication|recovery[-_. ]?code|verification[-_. ]?code|"
    r"security[-_. ]?code|access[-_. ]?token|private[-_. ]?key|"
    r"api[-_. ]?key|credit[-_. ]?card|card[-_. ]?number|"
    r"(^|[^a-z])cc-(?:name|number|exp|csc|type)\b|"
    r"(^|[^a-z])(?:otp|totp|pin|cvv|cvc|mfa|2fa|xterm|terminal)($|[^a-z])",
    re.IGNORECASE,
)
IDENTITY_ATTRIBUTES = frozenset(("id", "html-id", "html-input-name", "class", "html-class", "class-name"))
BLOCKED_ROLES = ("ROLE_PASSWORD_TEXT", "ROLE_TERMINAL", "ROLE_INPUT_METHOD_WINDOW")
EDITABLE_ROLES = (
    "ROLE_ENTRY",
    "ROLE_TEXT",
    "ROLE_PARAGRAPH",
    "ROLE_DOCUMENT_TEXT",
    "ROLE_DOCUMENT_WEB",
)
VISIBLE_STATES = ("STATE_SHOWING", "STATE_VISIBLE")
# GTK4 omits the deprecated ENABLED state. SENSITIVE confirms the control
# responds to interaction on both GTK3 and GTK4.
FIELD_STATES = ("STATE_EDITABLE", "STATE_FOCUSED", "STATE_SENSITIVE")
RENDERER_APPS = frozenset(
    {
        "brave",
        "brave browser",
        "brave-browser",
        "chrome",
        "chromium",
        "chromium-browser",
        "code",
        "code - oss",
        "com.brave.browser",
        "com.microsoft.vscode",
        "google chrome",
        "google-chrome",
        "microsoft edge",
        "visual studio code",
        "vscodium",
    }
)
PRIVATE_FRAME = re.compile(
    r"incognito|private browsing|sign[ -]?in|log[ -]?in|payment|checkout|wallet|authenticator",
    re.IGNORECASE,
)
RENDERER_WAIT_SECONDS = 0.15
FIELD_NOUN = r"(?:(?:text|input|search) )?(?:field|box|entry)"
FIELD_COMMAND = re.compile(
    rf"^(?:focus +(?:on +)?(?!on\b)|(?:put|place|move) (?:the |my )?(?:text )?cursor (?:in|into|to) +)"
    rf"(?:the )?(?P<label>.+?) +{FIELD_NOUN}$",
    re.IGNORECASE,
)
FIELD_REQUEST = re.compile(
    rf"^(?:focus +.*\b{FIELD_NOUN}\b(?=\s*[.!?]*$|[,;:]|\s+(?:and|then|type|paste|click|send)\b)"
    r"|(?:put|place|move) (?:the |my )?(?:text )?cursor\b)",
    re.IGNORECASE,
)
FIELD_BOUNDARY = re.compile(r"(?:[;,.!?]\s+|\s+(?:and(?: then)?|then)\s+)", re.IGNORECASE)
FIELD_UNSAFE = re.compile(
    r"\b(?:and|then|or|but|unless|if|instead|before|after|not|never|type|dictate|paste|"
    r"submit|send|click|press|address|omnibox|url|location bar|password|passcode|username|user[- ]?name|"
    r"e[- ]?mail|login|sign[- ]?in|account|member[- ]?id|payment|card|billing|bank|pin)\b",
    re.IGNORECASE,
)
FIELD_PRIVATE = re.compile(
    r"\b(?:username|email|current-password|new-password|one-time-code|tel|cc-[a-z-]+)\b",
    re.IGNORECASE,
)
FIELD_WEB_APP = re.compile(
    r"\b(?:brave|chrome|chromium|firefox|edge|vivaldi|opera|epiphany|librewolf|waterfox|falkon)\b",
    re.IGNORECASE,
)
FOCUS_SUCCESS = "Text field focused."
FOCUS_FAILURE = "I couldn't verify a unique visible text field. Focus it directly or say its exact label."


def _field_normalize(value):
    if not isinstance(value, str) or not value.isprintable():
        return ""
    return " ".join(unicodedata.normalize("NFC", value).casefold().split())


def focus_requested(text):
    """Identify an explicit named-field request without accepting a mixed command."""
    return any(FIELD_REQUEST.match(clause) for clause in FIELD_BOUNDARY.split(_field_normalize(text)))


def focus_label(text):
    """Extract one exact spoken label from a standalone field-focus request."""
    if not isinstance(text, str) or len(text) > 150:
        return None
    match = FIELD_COMMAND.fullmatch(_field_normalize(text).rstrip(" .!?"))
    if match is None:
        return None
    label = match["label"]
    if (
        len(label) > 80
        or label in {"the", "a", "an", "my", "this", "that", "it", "text", "input"}
        or not any(char.isalnum() for char in label)
        or re.search(r"[,;:!?/\\~]", label)
        or FIELD_UNSAFE.search(label)
        or SECURE_IDENTITY.search(label)
        or SECURE_VALUE.search(label)
    ):
        return None
    return label


class ProtectedField(ValueError):
    """Accessibility metadata identifies a protected target."""


def reason(answer):
    """Return a fixed diagnostic key without field data or dictation."""
    return {
        UNAVAILABLE: "focus",
        UNSUPPORTED: "unsupported",
        PROTECTED: "protected",
        FOCUS_CHANGED: "changed",
        CONTENTS_CHANGED: "changed",
        CARET_CHANGED: "changed",
        SELECTION_CHANGED: "changed",
        TOO_LONG: "too_long",
        NATIVE_TOO_LONG: "too_long",
        FIELD_TOO_LONG: "too_long",
        REJECTED: "rejected",
        CONTROL_CHARACTERS: "unsupported",
        UNVERIFIED: "unverified",
        CARET_UNVERIFIED: "unverified",
    }.get(answer, "")


def payload(text):
    """Return the literal dictated suffix, or None for an unrelated command."""
    match = PREFIX.match(text)
    return text[match.end() :] if match else None


def roles(api, *names):
    return {getattr(api, name) for name in names if hasattr(api, name)}


def has_states(node, api, names):
    state = node.getState()
    return not state.contains(api.STATE_DEFUNCT) and all(state.contains(getattr(api, name)) for name in names)


def children(node, limit):
    count = node.childCount
    if count < 0 or count > limit:
        raise ValueError("Accessibility tree exceeds the scan limit")
    return [node[i] for i in range(count)]


def _renderer_missing(frame):
    count = frame.get_child_count()
    if count == 0:
        return True
    if count != 1:
        return False
    child = frame.get_child_at_index(0)
    return child is None or child.get_role_name() == "invalid"


def warm_renderer(app_name, frame, pid, *, is_active, renderer_missing=None):
    """Ask an empty Chromium frame for metadata, then allow it to expose children."""
    if not isinstance(app_name, str) or app_name.casefold() not in RENDERER_APPS:
        return True
    try:
        needs_warmup = renderer_missing if renderer_missing is not None else lambda: _renderer_missing(frame)
        if frame.get_role_name() != "frame" or not needs_warmup():
            return True
        title = frame.get_name()
        if (
            not isinstance(title, str)
            or SECURE_APP.search(title)
            or SECURE_IDENTITY.search(title)
            or PRIVATE_FRAME.search(title)
            or frame.get_process_id() != pid
            or not is_active()
        ):
            return False
        # Chromium activates its renderer accessibility when ATK serves
        # extended properties. This does not change desktop preferences.
        frame.get_attributes()
        deadline = time.monotonic() + RENDERER_WAIT_SECONDS
        while is_active() and frame.get_process_id() == pid and frame.get_name() == title:
            if not needs_warmup():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            time.sleep(min(0.025, remaining))
    except Exception:
        pass
    return False


def secure_attributes(node, *, identity_only=False):
    # Inspect metadata only. The field's name or text can contain its actual
    # contents, so avoid reading either.
    attrs = node.get_attributes()
    if not isinstance(attrs, dict):
        return True
    for key, value in attrs.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return True
        key = key.casefold()
        if key in IDENTITY_ATTRIBUTES and SECURE_IDENTITY.search(re.sub(r"([a-z])([A-Z])", r"\1-\2", value)):
            return True
        if identity_only:
            continue
        value = value.casefold()
        if key in ("protected", "secret", "sensitive", "password"):
            if value not in ("false", "0", "no", "none"):
                return True
        if key in (
            "input-purpose",
            "input-type",
            "type",
            "html-type",
            "autocomplete",
            "xml-roles",
            "role",
            "text-input-type",
        ) and (SECURE_VALUE.search(value) or SECURE_IDENTITY.search(value)):
            return True
    return False


def active_target(api, *, diagnose=False, warm=False):
    windows = []
    desktop = api.Registry.getDesktop(0)
    frame_roles = roles(api, *FRAME_ROLES)
    for app in children(desktop, MAX_APPS):
        for window in children(app, MAX_WINDOWS):
            if window.getRole() in frame_roles and has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")):
                windows.append((app, window))
                if len(windows) != 1:
                    return None
    if len(windows) != 1:
        return None

    app, window = windows[0]
    app_name = app.name
    if not app_name or SECURE_APP.search(app_name):
        if app_name and diagnose:
            raise ProtectedField()
        return None
    pid = window.get_process_id()
    if pid <= 1 or app.get_process_id() != pid:
        return None
    if warm and not warm_renderer(
        app_name,
        window,
        pid,
        is_active=lambda: has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")),
    ):
        return None

    blocked = roles(api, *BLOCKED_ROLES)
    allowed = roles(api, *EDITABLE_ROLES)
    pending = [(window, (), False)]
    fields = []
    visited = 0
    while pending:
        node, ancestors, blocked_ancestor = pending.pop()
        visited += 1
        if visited > MAX_NODES or len(ancestors) > MAX_DEPTH:
            return None

        if not has_states(node, api, VISIBLE_STATES):
            continue
        role = node.getRole()
        blocked_here = blocked_ancestor or role in blocked
        lineage = (*ancestors, (node, role in allowed))
        if has_states(node, api, ("STATE_FOCUSED",)):
            if blocked_here or any(
                secure_attributes(item, identity_only=not editable_role)
                for item, editable_role in lineage
                if editable_role or diagnose
            ):
                if diagnose:
                    raise ProtectedField()
                return None
            if role in allowed and has_states(node, api, FIELD_STATES):
                if node.get_process_id() != pid:
                    return None
                fields.append(node)
                if len(fields) > 1:
                    return None

        # Focused editable controls are typically leaf-level. Traverse other
        # visible descendants to rule out an ambiguous focus target.
        pending.extend(
            (child, lineage, blocked_here) for child in children(node, min(MAX_NODES, MAX_NODES - visited + 1))
        )
    if len(fields) != 1:
        return None
    return window, fields[0], pid


def no_selection(text):
    try:
        return text.getNSelections() == 0
    except Exception:
        # Some AT-SPI providers omit selection support.
        return False


def _field_length_error(field, count, command):
    """Check an exposed length limit without reading existing field text."""
    raw = field.get_attributes()
    if not isinstance(raw, dict):
        return UNSUPPORTED
    attrs = {key.casefold(): value for key, value in raw.items() if isinstance(key, str)}
    tag = attrs.get("tag")
    html_field = isinstance(tag, str) and tag.casefold() in {"input", "textarea"}
    for key in ("maxlength", "max-length"):
        if key not in attrs:
            continue
        value = attrs[key]
        if value == "-1":
            continue
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,10}", value):
            return UNSUPPORTED
        capacity = int(value)
        html_limit = html_field or key == "maxlength"
        if capacity == 0 and not html_limit:
            # GTK's max-length property uses zero for unlimited text.
            continue
        if html_limit:
            # Linux AT-SPI exposes Unicode codepoint counts. HTML uses UTF-16
            # units, so use the safe maximum for existing unread codepoints.
            added = len(command.encode("utf-16-le")) // 2
            used = 2 * count
        else:
            added = len(command)
            used = count
        if used + added > capacity:
            return FIELD_TOO_LONG
    return None


def _window(pid, lock):
    """Bind native input to a real Wayland window owned by this user."""
    import gestures

    if lock(immediate=True):
        return None
    info = gestures._read("activewindow")
    if not isinstance(info, dict) or info.get("xwayland") is not False:
        return None
    observed = gestures._window_snapshot(info)
    process = Path("/proc", str(pid))
    if observed[0] != pid or process.stat().st_uid != os.getuid():
        return None
    # Field 22 is the Linux process start time. The comm field can contain
    # spaces or parentheses, so split after its final closing delimiter.
    fields = (process / "stat").read_bytes().rpartition(b") ")[2].split()
    if len(fields) <= 19 or not fields[19].isdigit():
        return None
    monitor = gestures._monitor_snapshot(gestures._read("monitors"), observed[-1], observed[4])
    return observed, int(fields[19]), monitor


def _window_identity(window):
    snapshot, started, monitor = window
    # The app can change its ordinary title when it accepts an edit. The
    # compositor snapshot still rejects protected titles at every check.
    return snapshot[:3] + snapshot[4:], started, monitor


def _named_field(api, label, *, warm=False):
    windows = [
        (app, window)
        for app in children(api.Registry.getDesktop(0), MAX_APPS)
        for window in children(app, MAX_WINDOWS)
        if window.getRole() in roles(api, *FRAME_ROLES) and has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE"))
    ]
    if len(windows) != 1:
        return None
    app, window = windows[0]
    pid = window.get_process_id()
    name = app.name
    if not name or SECURE_APP.search(name) or PRIVATE_FRAME.search(name) or pid <= 1 or app.get_process_id() != pid:
        return None
    if warm and not warm_renderer(
        name,
        window,
        pid,
        is_active=lambda: has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")),
    ):
        return None
    entry_roles = roles(api, "ROLE_ENTRY", "ROLE_TEXT", "ROLE_PARAGRAPH")
    document_roles = roles(api, "ROLE_DOCUMENT_WEB", "ROLE_DOCUMENT_FRAME")
    blocked_roles = roles(api, *BLOCKED_ROLES, "ROLE_DIALOG", "ROLE_ALERT", "ROLE_MENU", "ROLE_POPUP_MENU")
    chromium = name.casefold() in RENDERER_APPS
    content_only = chromium or FIELD_WEB_APP.search(name) is not None
    pending = [(window, (), None)]
    matches = []
    focused_nodes = []
    focused_editables = 0
    visited = 0
    while pending:
        node, ancestors, document = pending.pop()
        visited += 1
        if visited > MAX_NODES or len(ancestors) > MAX_DEPTH:
            return None
        if not has_states(node, api, VISIBLE_STATES):
            continue
        role = node.getRole()
        focused = has_states(node, api, ("STATE_FOCUSED",))
        if role in blocked_roles:
            if node == window or focused:
                return None
            continue
        if focused:
            focused_nodes.append(node)
        lineage = (*ancestors, node)
        if role in document_roles:
            document = node
        editable = role in entry_roles and has_states(node, api, ("STATE_EDITABLE",))
        if editable and focused:
            focused_editables += 1
            if focused_editables > 1 or not no_selection(node.queryText()):
                return None
        if editable and (not content_only or document is not None):
            attrs = node.get_attributes()
            if not isinstance(attrs, dict):
                return None
            if (
                attrs.get("name-from") in {"attribute", "related-element", "placeholder"}
                and attrs.get("explicit-name") == "true"
            ):
                named = _field_normalize(node.name)
            elif not chromium:
                # A toolkit label relation is separate from the editable value.
                labelled = [
                    relation.getTarget(0)
                    for relation in node.getRelationSet()
                    if relation.getRelationType() == api.RELATION_LABELLED_BY and relation.getNTargets() == 1
                ]
                named = _field_normalize(labelled[0].name) if len(labelled) == 1 else ""
            else:
                named = ""
            if named == label:
                if (
                    node.get_process_id() != pid
                    or not has_states(node, api, ("STATE_SENSITIVE", "STATE_FOCUSABLE"))
                    or any(secure_attributes(item, identity_only=item != node) for item in lineage)
                    or any(
                        FIELD_PRIVATE.search(attrs.get(key, ""))
                        for key in ("autocomplete", "type", "text-input-type", "html-input-name", "id")
                    )
                    or not no_selection(node.queryText())
                ):
                    return None
                matches.append((node, document, lineage))
                if len(matches) > 1:
                    return None
        pending.extend((child, lineage, document) for child in children(node, min(MAX_NODES, MAX_NODES - visited + 1)))
    if len(matches) != 1:
        return None
    node, document, lineage = matches[0]
    return window, node, pid, document, lineage, tuple(focused_nodes)


def _field_extent(api, target, observed, *, descend_hits=False):
    from point import bounds, contains

    window, field, _, document, lineage, _ = target
    viewport = document if document is not None else window
    coords = api.WINDOW_COORDS
    root = bounds(window.queryComponent().getExtents(coords))
    outer = observed[0][5]
    if any(abs(a - b) > 12 for a, b in zip(root, (0, 0, *outer[2:]))):
        return None
    field_rect = bounds(field.queryComponent().getExtents(coords))
    clip = bounds(viewport.queryComponent().getExtents(coords))
    if not contains(clip, field_rect) or not contains(root, field_rect):
        return None
    x, y, width, height = field_rect
    global_rect = outer[0] + x, outer[1] + y, width, height
    if not contains(observed[2][1], global_rect):
        return None
    for ancestor in lineage:
        if ancestor.getRole() in roles(api, "ROLE_SCROLL_PANE", "ROLE_VIEWPORT"):
            if not contains(bounds(ancestor.queryComponent().getExtents(coords)), field_rect):
                return None
    center = x + width // 2, y + height // 2
    hit = viewport.queryComponent().getAccessibleAtPoint(*center, coords)
    if descend_hits:
        # GTK containers may return the direct child at this point. Walk only
        # the proven chain to the chosen field. A hit on a sibling still fails.
        container = viewport
        for _ in range(MAX_DEPTH):
            if hit is None or hit == container or hit == field or hit not in lineage:
                break
            container = hit
            hit = container.queryComponent().getAccessibleAtPoint(*center, coords)
        if hit == container:
            return None
    # Providers can return content nested within the field. A sibling,
    # overlay, missing hit or an ancestor alone cannot prove visibility.
    for _ in range(MAX_DEPTH):
        if hit is None or hit == viewport:
            return None
        if hit == field:
            return field_rect
        hit = hit.parent
    return None


def _field_uncovered(observed, extent):
    from gestures import _read, _rect

    window = observed[0]
    origin_x, origin_y = window[5][:2]
    x, y, width, height = extent
    left, top = origin_x + x, origin_y + y
    clients = _read("clients")
    if not isinstance(clients, list) or len(clients) > MAX_WINDOWS:
        return False
    for client in clients:
        if (
            client.get("address", "").casefold() == window[1]
            or client.get("mapped") is not True
            or client.get("hidden") is True
            or client.get("monitor") != window[6]
            or (client.get("workspace", {}).get("id") != window[4] and client.get("pinned") is not True)
        ):
            continue
        ox, oy, ow, oh = _rect(*client["at"], *client["size"])
        if left < ox + ow and left + width > ox and top < oy + oh and top + height > oy:
            return False
    return True


def focus_field(label):
    """Focus one verified field in the current window under the caller's input ticket."""
    try:
        import preferences
        import pyatspi
        from freefall_voice import SessionLockCheck, voice_screen_requested

        def permission():
            return (
                os.environ.get("FREEFALL_ASSISTANT_BACKEND") == "local"
                and os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")
                and os.environ.get("WAYLAND_DISPLAY")
                and preferences.load().get("reviewed_gestures") is True
                and voice_screen_requested()
            )

        if not isinstance(label, str) or focus_label(f"focus the {label} field") != label or not permission():
            return FOCUS_FAILURE
        lock = SessionLockCheck()
        if lock(immediate=True):
            return FOCUS_FAILURE
        candidate = _named_field(pyatspi, label, warm=True)
        if candidate is None:
            return FOCUS_FAILURE
        window, field, pid, *_ = candidate
        observed = _window(pid, lock)
        if observed is None or PRIVATE_FRAME.search(observed[0][3]):
            return FOCUS_FAILURE
        extent = _field_extent(pyatspi, candidate, observed)
        if (
            extent is None
            or _named_field(pyatspi, label) != candidate
            or _field_extent(pyatspi, candidate, observed) != extent
            or not _field_uncovered(observed, extent)
            or _window(pid, lock) != observed
            or not permission()
            or lock(immediate=True)
        ):
            return FOCUS_FAILURE
        if not has_states(field, pyatspi, ("STATE_FOCUSED",)) and not field.queryComponent().grabFocus():
            return FOCUS_FAILURE
        deadline = time.monotonic() + 0.3
        while time.monotonic() < deadline:
            if _window(pid, lock) != observed or not permission():
                break
            if active_target(pyatspi, diagnose=True) == (window, field, pid):
                return FOCUS_SUCCESS if no_selection(field.queryText()) else FOCUS_FAILURE
            time.sleep(0.025)
    except Exception:
        pass
    return FOCUS_FAILURE


def _native_insert(command, api, target, text, caret, count):
    import preferences
    import text_input
    from freefall_voice import SessionLockCheck, voice_screen_requested

    if not preferences.load()["reviewed_gestures"] or not voice_screen_requested():
        return UNSUPPORTED
    if len(command) > text_input.MAX_TEXT:
        return NATIVE_TOO_LONG
    if not no_selection(text):
        return SELECTION_CHANGED
    lock = SessionLockCheck()
    pid = target[2]
    try:
        expected = _window(pid, lock)
    except (OSError, ValueError):
        return UNAVAILABLE
    if expected is None:
        return UNAVAILABLE
    field = target[1]

    def monaco_entry():
        if expected[0][2].casefold() != "com.microsoft.vscode" or field.getRole() != api.ROLE_ENTRY:
            return False
        attrs = field.get_attributes()
        return attrs.get("class") == "native-edit-context" and attrs.get("roledescription") == "editor"

    def same_field(*, before_input):
        if active_target(api, diagnose=True) != target:
            return False
        observed = _window(pid, lock)
        if observed is None:
            return False
        if before_input:
            return observed == expected
        return _window_identity(observed) == _window_identity(expected)

    declined = UNSUPPORTED
    placeholder = False

    def ready():
        nonlocal declined
        declined = FOCUS_CHANGED
        try:
            if not voice_screen_requested() or not preferences.load()["reviewed_gestures"]:
                declined = UNSUPPORTED
                return False
            if not same_field(before_input=True):
                return False
            if text.characterCount != count:
                declined = CONTENTS_CHANGED
                return False
            if text.caretOffset != caret:
                declined = CARET_CHANGED
                return False
            if not no_selection(text):
                declined = SELECTION_CHANGED
                return False
            if placeholder:
                current = field.queryText()
                if (
                    not monaco_entry()
                    or current.characterCount != 1
                    or current.caretOffset != 0
                    or not no_selection(current)
                    or current.getText(0, 1) != "\n"
                ):
                    declined = CONTENTS_CHANGED
                    return False
            if not same_field(before_input=True) or lock(immediate=True):
                return False
            if length_error := _field_length_error(target[1], count, command):
                declined = length_error
                return False
            return True
        except ProtectedField:
            declined = PROTECTED
        except Exception:
            pass
        return False

    try:
        # The blank Monaco native edit context can expose a synthetic newline.
        # Read only that single character, under the same focus guard as input.
        if count == 1 and caret == 0 and same_field(before_input=True) and monaco_entry():
            placeholder = text.getText(0, 1) == "\n"
        if not text_input.send(command, ready):
            return UNVERIFIED
        end = caret + len(command)
        deadline = time.monotonic() + NATIVE_VERIFY_SECONDS
        while time.monotonic() < deadline:
            if not same_field(before_input=False):
                return UNVERIFIED
            after = field.queryText()
            count_matches = after.characterCount == count + len(command)
            if not count_matches and placeholder:
                count_matches = after.characterCount == len(command) and monaco_entry()
            if count_matches and after.caretOffset == end and no_selection(after):
                if after.getText(caret, end) == command and same_field(before_input=False):
                    return "Text inserted."
                return UNVERIFIED
            time.sleep(0.025)
    except text_input.Unavailable:
        return declined
    except Exception:
        # The helper may already have sent part of the request.
        pass
    return UNVERIFIED


def _insert(command, api, *, guarded=False):
    def focused():
        return active_target(api, diagnose=guarded)

    target = active_target(api, diagnose=guarded, warm=True)
    if target is None:
        return UNAVAILABLE
    window, field, _ = target
    try:
        editable = field.queryEditableText()
    except NotImplementedError:
        if not guarded:
            return UNAVAILABLE
        editable = None
    else:
        if editable is None:
            return UNAVAILABLE
    text = field.queryText()
    caret = text.caretOffset
    count = text.characterCount
    if type(caret) is not int or type(count) is not int or not 0 <= caret <= count:
        return UNAVAILABLE

    # Revalidate the target and caret immediately before modifying it.
    # An accessibility proxy can survive a focus change or application exit.
    if focused() != target:
        return FOCUS_CHANGED
    if not has_states(window, api, (*VISIBLE_STATES, "STATE_ACTIVE")):
        return UNAVAILABLE
    if not has_states(field, api, (*VISIBLE_STATES, *FIELD_STATES)):
        return UNAVAILABLE
    selection_empty = no_selection(text)
    if text.characterCount != count:
        return CONTENTS_CHANGED
    if text.caretOffset != caret:
        return CARET_CHANGED
    if length_error := _field_length_error(field, count, command):
        return length_error
    if editable is None:
        return _native_insert(command, api, target, text, caret, count) if guarded else UNAVAILABLE
    try:
        # AT-SPI offsets count characters, while InsertText length counts UTF-8 bytes.
        if not editable.insertText(caret, command, len(command.encode("utf-8"))):
            return REJECTED
        if focused() != target:
            return UNVERIFIED
        # A successful receipt can also accompany a truncated insertion. Inspect
        # only the new span, and only if the field grew by its expected size.
        after = field.queryText()
        size = len(command)
        if after.characterCount != count + size or after.getText(caret, caret + size) != command:
            return UNVERIFIED
    except Exception:
        # The call may have reached the application. Leave the field as-is.
        return UNVERIFIED

    # Some widgets insert at the supplied offset without moving the caret.
    # Keep a selection or a moved caret, and only advance a verified, still
    # focused field. A failed move does not undo or repeat inserted text.
    end = caret + size
    try:
        if (
            selection_empty
            and focused() == target
            and no_selection(after)
            and after.characterCount == count + size
            and after.caretOffset == caret
        ):
            if not after.setCaretOffset(end) or after.caretOffset != end:
                return CARET_UNVERIFIED
    except Exception:
        return CARET_UNVERIFIED
    return "Text inserted."


def _request(text: str, *, guarded: bool) -> str | None:
    command = payload(text)
    if command is None:
        return None
    if not command.strip():
        return "Say what you want to type after the dictation command."
    if len(command) > MAX_TEXT:
        return TOO_LONG
    if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in command):
        return CONTROL_CHARACTERS
    try:
        import pyatspi

        return _insert(command, pyatspi, guarded=guarded)
    except ProtectedField:
        return PROTECTED
    except Exception:
        # No privileged or global input fallback for failed accessibility
        # queries. The caller bounds subprocess lifetime.
        return UNAVAILABLE


def insert(text: str) -> str | None:
    return _request(text, guarded=False)


def insert_guarded(text: str) -> str | None:
    """Allow native input only inside a supervised local input ticket."""
    return _request(text, guarded=True)


def _draft_extent(api, target, window):
    root, field, pid = target
    document_roles = roles(api, "ROLE_DOCUMENT_WEB", "ROLE_DOCUMENT_FRAME")
    blocked = roles(api, "ROLE_DIALOG", "ROLE_ALERT", "ROLE_MENU", "ROLE_POPUP_MENU")
    lineage = []
    document = None
    current = field
    for _ in range(MAX_DEPTH):
        if current is None or current.getRole() in blocked:
            return None
        lineage.append(current)
        if document is None and current.getRole() in document_roles:
            document = current
        if current == root:
            return _field_extent(api, (root, field, pid, document, lineage, ()), window, descend_hits=True)
        current = current.parent
    return None


def _empty_draft(field):
    text = field.queryText()
    return (
        type(text.characterCount) is int and text.characterCount == 0 and text.caretOffset == 0 and no_selection(text)
    )


def insert_draft(literal, expected_identity, check) -> bool:
    """Commit a printable draft once into the empty field of an approved new window."""
    import preferences
    import text_input
    from freefall_voice import SessionLockCheck, voice_screen_requested

    if (
        not isinstance(literal, str)
        or not literal.strip()
        or len(literal) > text_input.MAX_TEXT
        or not literal.isprintable()
        or not isinstance(expected_identity, tuple)
        or len(expected_identity) != 3
        or not isinstance(expected_identity[0], str)
        or type(expected_identity[1]) is not int
        or type(expected_identity[2]) is not int
        or not callable(check)
    ):
        return False
    if not voice_screen_requested() or not preferences.load()["reviewed_gestures"]:
        return False
    try:
        import pyatspi
    except ImportError:
        return False

    address, pid, started = expected_identity
    lock = SessionLockCheck()

    def foreground():
        observed = _window(pid, lock)
        if observed is None or observed[0][:2] != (pid, address.casefold()) or observed[1] != started:
            return None
        return observed

    deadline = time.monotonic() + DRAFT_READY_SECONDS
    while True:
        check()
        try:
            expected = foreground()
            if expected is None or PRIVATE_FRAME.search(expected[0][3]):
                return False
            target = active_target(pyatspi, diagnose=True)
            if target is not None:
                field = target[1]
                if target[2] != pid or not _empty_draft(field) or _field_length_error(field, 0, literal):
                    return False
                extent = _draft_extent(pyatspi, target, expected)
                if extent is None or not _field_uncovered(expected, extent):
                    return False
                break
        except Exception:
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.025)

    cancelled = None

    def consent():
        nonlocal cancelled
        try:
            check()
        except Exception as exc:
            cancelled = exc
            raise

    def ready():
        consent()
        try:
            if (
                not voice_screen_requested()
                or not preferences.load()["reviewed_gestures"]
                or foreground() != expected
                or active_target(pyatspi, diagnose=True) != target
                or _draft_extent(pyatspi, target, expected) != extent
                or not _field_uncovered(expected, extent)
                or not _empty_draft(field)
                or _field_length_error(field, 0, literal)
                or foreground() != expected
            ):
                return False
        except Exception:
            return False
        consent()
        return True

    try:
        if not text_input.send(literal, ready):
            return False
        deadline = time.monotonic() + NATIVE_VERIFY_SECONDS
        size = len(literal)
        while time.monotonic() < deadline:
            current = foreground()
            if (
                current is None
                or _window_identity(current) != _window_identity(expected)
                or active_target(pyatspi, diagnose=True) != target
            ):
                return False
            after = field.queryText()
            if after.characterCount == size and after.caretOffset == size and no_selection(after):
                if after.getText(0, size) != literal or active_target(pyatspi, diagnose=True) != target:
                    return False
                current = foreground()
                return current is not None and _window_identity(current) == _window_identity(expected)
            time.sleep(0.025)
    except Exception:
        # The helper may have committed. Never retry a draft.
        pass
    finally:
        if cancelled is not None:
            raise cancelled
    return False


if __name__ == "__main__":
    request = sys.stdin.read(MAX_TEXT + 32)
    print(json.dumps(insert(request)), flush=True)
