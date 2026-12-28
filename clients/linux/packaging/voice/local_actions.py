"""Recognize a small set of reliable desktop actions without a remote planner."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from urllib.parse import urlencode

DISTRIBUTION_APP_DIR = Path("/usr/share/applications")
VSCODE_DESKTOP_ID = "com.microsoft.VSCode.desktop"
VSCODE_EXECUTABLE = Path("/usr/share/code/code")
_xdg_data_home = Path(os.environ.get("XDG_DATA_HOME", ""))
APP_DIRS = (
    (_xdg_data_home if _xdg_data_home.is_absolute() else Path.home() / ".local/share") / "applications",
    Path.home() / ".local/share/flatpak/exports/share/applications",
    Path("/usr/local/share/applications"),
    DISTRIBUTION_APP_DIR,
    Path("/var/lib/flatpak/exports/share/applications"),
)
APP_ALIASES = {
    "brave": ("brave-browser.desktop", "com.brave.Browser.desktop"),
    "brave browser": ("brave-browser.desktop", "com.brave.Browser.desktop"),
    "firefox": ("org.mozilla.firefox.desktop", "firefox.desktop"),
    "calculator": ("org.gnome.Calculator.desktop",),
    "files": ("org.gnome.Nautilus.desktop", "thunar.desktop"),
    "file manager": ("org.gnome.Nautilus.desktop", "thunar.desktop"),
    "settings": ("org.gnome.Settings.desktop", "xfce-settings-manager.desktop"),
    "text editor": ("org.gnome.TextEditor.desktop",),
    "editor": ("org.gnome.TextEditor.desktop",),
    "terminal": ("kitty.desktop", "org.gnome.Console.desktop"),
    "kitty": ("kitty.desktop",),
    "vs code": ("com.microsoft.VSCode.desktop", "code.desktop"),
    "vscode": ("com.microsoft.VSCode.desktop", "code.desktop"),
    "visual studio code": ("com.microsoft.VSCode.desktop", "code.desktop"),
    "v s code": ("com.microsoft.VSCode.desktop", "code.desktop"),
    "spotify": ("com.spotify.Client.desktop", "spotify.desktop"),
}
SITES = {
    "youtube": "https://www.youtube.com/",
    "youtube music": "https://music.youtube.com/",
    "gmail": "https://mail.google.com/",
    "github": "https://github.com/",
}
ONES = dict(
    zip(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split(),
        range(20),
    )
)
TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10)))


def number(text: str) -> int | None:
    text = text.strip().replace("-", " ")
    if text.isdecimal():
        return int(text) if len(text) <= 3 else None
    if text == "one hundred":
        return 100
    words = text.split()
    if len(words) == 1:
        return ONES.get(text, TENS.get(text))
    if len(words) == 2 and words[0] in TENS and words[1] in ONES and 0 < ONES[words[1]] < 10:
        return TENS[words[0]] + ONES[words[1]]
    return None


_POLITE_PREFIX = re.compile(r"^(?:please |can you |could you |would you |i want you to )+")
_POLITE_SUFFIX = re.compile(r"[, ]+please$")
_LAUNCH_LEAD = re.compile(
    r"^(?:(?:hey|please|okay|ok|alright|all right|now|so|well|just(?: like)?|um+|uh+|"
    r"(?:can|could|would|will) you|i (?:want|need) you to|"
    r"i['’]d like you to|i would like you to|i['’]d rather you|let['’]s)[ ,.!?…]+)+"
)
_APP_NAME_GAP = r"(?: *(?:\.{3}|…) *| *[.,](?: +|$)| +|$)"
_LAUNCH_HEAD = re.compile(
    rf"^(?:open(?: up)?|launch|start(?: up)?|pull up|fire up|mind (?:opening(?: up)?|launching|starting))"
    rf"{_APP_NAME_GAP}"
)
_LAUNCH_INVERTED = re.compile(r"^(?:get (.+) open|bring (.+) up)$")
_LAUNCH_VERIFIED = re.compile(r"^get me into(?: |$)")
_LAUNCH_FRAGMENT = re.compile(rf"^(?:the|my|your|this|that|a|an){_APP_NAME_GAP}")
_APP_HESITATION = re.compile(r"^(?:um+|uh+)(?: *[,.…] +| +|$)")
_APP_NAME_DESC = re.compile(r"^(?:app|application) (?:named|called)(?: |$)")
_LAUNCH_COURTESY = re.compile(
    r"(?:[,.?!… ]+(?:for me|please|if possible|instead|now|real quick|thanks|thank you|will you))+$"
)
_APP_NAME = re.compile(r"[\w .-]{1,80}")
_INCOMPLETE_APP_NAME = {"", "up", "the", "my", "your", "this", "that", "a", "an", "app", "application"}
_LAUNCH_QUALIFICATION = re.compile(
    r"\b(?:if|unless|provided that|only when|only after|when (?:i|you|the)|until|i mean|never mind|"
    r"cancel(?: that)?|later|tomorrow|tonight|next (?:week|month)|"
    r"at (?:\d{1,2}(?::\d{2})?|noon|midnight)|after (?:work|lunch|dinner)|"
    r"in (?:\d+|one|two|three|a few) (?:seconds?|minutes?|hours?))\b"
)
_REPEATED_LAUNCH_VERB = re.compile(
    r"^(?:open|launch|start|pull up|fire up|run|install|uninstall|delete|remove|close|quit|restart|"
    r"stop|don't|don’t|do not|never)\b"
)
_GENERIC_PRIVATE_APP = re.compile(r"^(?:password|credential|passphrase) (?:manager|vault)$")


def launch_request(text: str) -> tuple[str, str] | None:
    """Identify a standalone launch or a launch that needs to stop or clarify."""
    if not isinstance(text, str) or not text.isprintable():
        return None
    value = _LAUNCH_LEAD.sub("", clean(text).rstrip("…").strip())
    value = _LAUNCH_COURTESY.sub("", value)
    kind = "app"
    if head := _LAUNCH_HEAD.match(value):
        name = value[head.end() :]
    elif inverted := _LAUNCH_INVERTED.fullmatch(value):
        name = inverted[1] or inverted[2]
    elif head := _LAUNCH_VERIFIED.match(value):
        name = value[head.end() :]
        kind = "verified"
    else:
        qualifier = re.match(r"^(?:get .{1,80}? open|bring .{1,80}? up) (.+)$", value)
        if qualifier is not None and _LAUNCH_QUALIFICATION.search(qualifier[1]):
            return "rejected", ""
        return None
    name = _APP_HESITATION.sub("", name)
    name = _LAUNCH_FRAGMENT.sub("", name).removesuffix(" app").strip()
    name = _APP_HESITATION.sub("", name)
    name = _APP_NAME_DESC.sub("", name)
    if name in _INCOMPLETE_APP_NAME:
        return "incomplete", ""
    if (
        (_LAUNCH_QUALIFICATION.search(re.split(r"\b(?:and|then)\b", name, maxsplit=1)[0]) and name != "spot if i")
        or _REPEATED_LAUNCH_VERB.match(name)
        or _GENERIC_PRIVATE_APP.fullmatch(name)
        or re.match(r"^(?:file|folder|directory) (?:named|called)\b", name)
    ):
        return "rejected", ""
    if not _APP_NAME.fullmatch(name):
        return None
    if re.search(r"\b(?:and|then|with|to|but|not|instead|except|or|from|please)\b", name):
        return None
    if name == "internet browser":
        name = "browser"
    return kind, name


def launch_target(text: str) -> str | None:
    """Return the literal name from a complete standalone launch phrase."""
    request = launch_request(text)
    return request[1] if request is not None and request[0] == "app" else None


def clean(text: str) -> str:
    text = " ".join(text.casefold().strip().split()).strip(" .,!?:;")
    text = _POLITE_PREFIX.sub("", text)
    return _POLITE_SUFFIX.sub("", text).strip(" .,!?:;")


def run(argv: list[str], result: str) -> str:
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=4, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "That desktop control is unavailable. Try again when it is connected."
    if proc.returncode:
        return "That desktop control did not respond. Check its connection and try again."
    return result


def gio():
    from gi.repository import Gio

    return Gio


def visible(app) -> bool:
    if app is None or not app.should_show() or app.get_boolean("Terminal"):
        return False
    # Desktop metadata is interpreted by GIO with no supplied arguments.
    # Exclude entries which explicitly invoke a command interpreter.
    executable = getattr(app, "get_executable", lambda: "app")()
    return (
        isinstance(executable, str)
        and bool(executable)
        and Path(executable).name
        not in {
            "sh",
            "bash",
            "dash",
            "zsh",
            "fish",
            "sudo",
            "pkexec",
        }
    )


def safe_desktop_file(desktop: Path) -> bool:
    """Only launch installed metadata in owner-controlled directories."""
    try:
        resolved = desktop.resolve(strict=True)
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002:
            return False
        distribution_group_write = bool(info.st_mode & 0o020)
        if distribution_group_write and (
            info.st_uid != 0
            or info.st_gid != 0
            or 0 in {os.geteuid(), os.getegid(), *os.getgroups()}
            or os.access(resolved, os.W_OK, effective_ids=True)
            or desktop.absolute() != resolved
            or resolved.parent != DISTRIBUTION_APP_DIR
        ):
            return False
        for parent in {*desktop.absolute().parents, *resolved.parents}:
            info = parent.stat()
            if distribution_group_write and (info.st_uid != 0 or info.st_mode & 0o022):
                return False
            if info.st_uid not in (0, os.getuid()):
                return False
            if info.st_mode & 0o022 and not (info.st_uid == 0 and info.st_mode & stat.S_ISVTX):
                return False
        return True
    except (OSError, RuntimeError):
        return False


def under_user_systemd() -> bool:
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    return bool(os.environ.get("INVOCATION_ID")) and (runtime / "systemd/private").is_socket()


class PlaybackTarget(str):
    """A successful local application operation with a verified media target."""

    def __new__(cls, text: str, player: str):
        result = super().__new__(cls, text)
        result.player = player
        return result


class MissingApp(str):
    """An exact application lookup with no installed desktop entry."""

    def __new__(cls, name: str):
        result = super().__new__(cls, f"I couldn't find an installed app called {name}.")
        result.name = name
        return result


class MissingFocus(str):
    """No running application matched before any focus attempt."""

    def __new__(cls, name: str):
        result = super().__new__(cls, "Could not find a unique running application. Focus it yourself and ask again.")
        result.name = name
        return result


NAVIGATION_RESTRICTED = re.compile(
    r"\b(?:apps?|applications?|programs?|software|browser|install|packages?|download|files?|folders?|directory|path|"
    r"passwords?|passphrases?|pin|credentials?|secrets?|tokens?|private|vault|payment|bank|wallet|account|"
    r"security|sudo|terminal|my|your|and|then|with|to|or|but|not|instead|except|delete|send|purchase|transfer)\b"
)


def valid_unresolved_navigation(text: str) -> bool:
    """Allow plausible multiword interface labels after an exact local lookup miss."""
    if not isinstance(text, str) or not text.isprintable():
        return False
    match = re.fullmatch(
        r"(?:open|switch to|bring up|focus) (?:(?:the|this|that) )?([a-z0-9]+(?:-[a-z0-9]+)*(?: [a-z0-9]+(?:-[a-z0-9]+)*){1,5})",
        clean(text),
    )
    if not match:
        return False
    name = match[1]
    return name not in APP_ALIASES and name not in SITES and not NAVIGATION_RESTRICTED.search(name)


def canonical_app_name(name: str) -> bool:
    return (
        bool(re.fullmatch(r"[\w .-]{1,80}", name))
        and name == clean(name)
        and not re.search(r"\b(?:and|then|with|to)\b", name)
    )


def launch_in_scope(action: str, argument: str) -> str:
    # Apps created by a service otherwise inherit its cgroup and may die
    # when the voice service restarts. The transient scope follows the
    # helper's lifetime and lets surviving desktop apps have their own unit.
    # Requests travel over stdin, keeping search text out of argv and logs.
    try:
        response = subprocess.run(
            [
                "/usr/bin/systemd-run",
                "--user",
                "--scope",
                "--quiet",
                "--collect",
                "--",
                "/usr/bin/python3",
                "-I",
                str(Path(__file__).resolve()),
                "--scope-launch",
            ],
            input=json.dumps({"action": action, "argument": argument}),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            timeout=10,
        )
        if response.returncode == 0:
            result = json.loads(response.stdout)
            if isinstance(result, str) and result:
                return result
            if (
                action == "app"
                and isinstance(result, dict)
                and result.get("player") == "spotify"
                and isinstance(result.get("text"), str)
                and result["text"]
            ):
                return PlaybackTarget(result["text"], "spotify")
            if (
                action == "app"
                and isinstance(result, dict)
                and result.get("missing_app") == argument
                and canonical_app_name(argument)
                and result.get("text") == MissingApp(argument)
            ):
                return MissingApp(argument)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return "Could not open that item in your desktop session."


def focus_app(name: str) -> str:
    """Focus a unique user-owned app using a validated Hyprland window address."""
    from hosted import BLOCKED_APP, app_matches

    try:
        reply = subprocess.run(
            ["/usr/bin/hyprctl", "clients", "-j"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        matches = []
        matched_name = False
        for window in json.loads(reply.stdout):
            pid = window.get("pid")
            address = window.get("address", "")
            names = [window.get("class", ""), window.get("initialClass", "")]
            if not all(isinstance(value, str) for value in names):
                return "Could not focus that application."
            if not app_matches(name, names):
                continue
            matched_name = True
            if (
                not isinstance(address, str)
                or not re.fullmatch(r"0x[0-9a-f]+", address)
                or window.get("hidden")
                or window.get("mapped") is False
                or type(pid) is not int
                or pid <= 1
                or any(BLOCKED_APP.search(value) for value in names)
            ):
                continue
            try:
                proc = Path("/proc") / str(pid)
                if proc.stat().st_uid != os.getuid() or BLOCKED_APP.search((proc / "exe").readlink().name):
                    continue
            except OSError:
                continue
            matches.append(address)
        if not matched_name:
            return MissingFocus(name)
        if len(matches) != 1:
            return "Could not find a unique running application. Focus it yourself and ask again."
        result = _focus_dispatch(matches[0], "Focused " + name + ".")
        if not result.startswith("Focused "):
            return result
        active = subprocess.run(
            ["/usr/bin/hyprctl", "activewindow", "-j"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        if json.loads(active.stdout).get("address") != matches[0]:
            return "Could not verify that the requested application became active."
        return PlaybackTarget(result, "spotify") if name == "spotify" else result
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        return "Could not focus that application."


def launch_app(name: str) -> str:
    if under_user_systemd():
        return launch_in_scope("app", name)
    return _launch_app(name)


def _window_key(value) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold()) if isinstance(value, str) else ""


def _app_window_keys(desktop_id, display_name, app):
    wm_class = getattr(app, "get_string", lambda _key: None)("StartupWMClass")
    executable = getattr(app, "get_executable", lambda: "")()
    values = [desktop_id.removesuffix(".desktop"), display_name, wm_class]
    # Wraps many apps using the same executable.
    if executable and Path(executable).name not in {"flatpak", "env", "app"}:
        values.append(Path(executable).name)
    return set(filter(None, map(_window_key, values)))


_GENERIC_WINDOW_CLASS = re.compile(
    r"(?:electron|chromium|chrome|cef|webkit|python|pypy|ruby|perl|node|nodejs|java|javaw|wine|dotnet|"
    r"nwruntime|qt|gtk|sh|bash|dash|zsh|fish|busybox|flatpak|env|app|application|unknown)\d*\Z"
)
_GLYPH_WINDOW_ALIASES = {
    "org.mozilla.firefox.desktop": ("firefox",),
    "com.brave.Browser.desktop": ("brave-browser",),
    "com.spotify.Client.desktop": ("spotify",),
    VSCODE_DESKTOP_ID: ("code",),
}


def _glyph_window_keys(desktop_id, _display_name, app):
    # Display names and executable basenames can be shared by unrelated
    # windows. Bind only desktop IDs and specific declared window classes.
    values = [
        desktop_id.removesuffix(".desktop"),
        getattr(app, "get_string", lambda _key: None)("StartupWMClass"),
        *_GLYPH_WINDOW_ALIASES.get(desktop_id, ()),
    ]
    return {key for value in values if (key := _window_key(value)) and not _GENERIC_WINDOW_CLASS.fullmatch(key)}


def _hypr_windows(command):
    output = subprocess.check_output(["/usr/bin/hyprctl", command, "-j"], timeout=1, stderr=subprocess.DEVNULL)
    return json.loads(output)


def _focus_dispatch(address, success, *, before_dispatch=None):
    if not isinstance(address, str) or not re.fullmatch(r"0x[1-9a-f][0-9a-f]*", address):
        return "Could not verify the window address."
    command = ["focuswindow", f"address:{address}"]
    if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
        version = _hypr_windows("version")
        match = re.match(r"^v?(\d+)\.(\d+)", version.get("version", ""))
        if match and tuple(map(int, match.groups())) >= (0, 55):
            # Hyprland 0.55 introduced Lua dispatchers alongside legacy commands.
            command = [f'hl.dsp.focus({{window = "address:{address}"}})']
    if before_dispatch is not None:
        before_dispatch()
    return run(["/usr/bin/hyprctl", "dispatch", *command], success)


def _window_matches(window, keys):
    return isinstance(window, dict) and any(_window_key(window.get(name)) in keys for name in ("class", "initialClass"))


def _window_identity(window, keys):
    if not isinstance(window, dict) or window.get("hidden") or window.get("mapped") is False:
        return None
    if not _window_matches(window, keys):
        return None
    pid, address = window.get("pid"), window.get("address")
    if (
        type(pid) is not int
        or pid <= 1
        or not isinstance(address, str)
        or not re.fullmatch(r"0x[1-9a-f][0-9a-f]*", address)
    ):
        return None
    try:
        proc = Path("/proc") / str(pid)
        if proc.stat().st_uid == os.getuid():
            # The ID of a window and its PID can both be recycled.
            fields = (proc / "stat").read_text().rsplit(") ", 1)[-1].split()
            return address, pid, int(fields[19])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _existing_window(keys, *, before_focus=None, observe=None):
    if active := _window_identity(_hypr_windows("activewindow"), keys):
        return active
    candidates = [window for window in _hypr_windows("clients") if _window_matches(window, keys)]
    if not candidates:
        return None
    target = _window_identity(candidates[0], keys) if len(candidates) == 1 else None
    if target is None:
        raise ValueError("Could not verify a unique existing window")
    if before_focus is None:
        focused = _focus_dispatch(target[0], "Focused.")
    else:

        def confirm_target():
            current = [window for window in _hypr_windows("clients") if _window_matches(window, keys)]
            if len(current) != 1 or _window_identity(current[0], keys) != target:
                raise ValueError("Could not verify the existing window")
            before_focus()

        focused = _focus_dispatch(target[0], "Focused.", before_dispatch=confirm_target)
    if focused != "Focused.":
        raise ValueError("Could not verify a unique existing window")
    deadline = time.monotonic() + 0.6
    while time.monotonic() < deadline:
        if observe is not None:
            observe()
        if _window_identity(_hypr_windows("activewindow"), keys) == target:
            return target
        time.sleep(0.05)
    raise ValueError("Could not verify focus")


def _wait_for_window(keys) -> bool:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        # GIO only confirms transport. A new app may still be starting.
        if _window_identity(_hypr_windows("activewindow"), keys):
            return True
        time.sleep(0.1)
    return False


def _trusted_vscode_program() -> bool:
    try:
        if VSCODE_EXECUTABLE.resolve(strict=True) != VSCODE_EXECUTABLE:
            return False
        mode = VSCODE_EXECUTABLE.stat().st_mode
        if not stat.S_ISREG(mode) or not mode & stat.S_IXUSR:
            return False
        for path in (VSCODE_EXECUTABLE, *VSCODE_EXECUTABLE.parents):
            info = path.stat()
            if info.st_uid != 0 or info.st_mode & 0o002:
                return False
            if info.st_mode & 0o020 and (
                info.st_gid != 0
                or 0 in {os.geteuid(), os.getegid(), *os.getgroups()}
                or os.access(path, os.W_OK, effective_ids=True)
            ):
                return False
        return True
    except (OSError, RuntimeError):
        return False


def _accessible_launch_entry(desktop_id, app):
    """Enable the renderer tree on a fresh launch of the stock VS Code package."""
    if desktop_id != VSCODE_DESKTOP_ID or os.environ.get("FREEFALL_ASSISTANT_BACKEND") != "local":
        return app
    source = DISTRIBUTION_APP_DIR / VSCODE_DESKTOP_ID
    # Accept the vendor's precise launch entry. A user override or another
    # package revision retains its own command without extra arguments.
    if (
        getattr(app, "get_filename", lambda: None)() != str(source)
        or getattr(app, "get_string", lambda _key: None)("Exec") != f"{VSCODE_EXECUTABLE} %F"
        or getattr(app, "get_executable", lambda: None)() != str(VSCODE_EXECUTABLE)
        or not safe_desktop_file(source)
        or not _trusted_vscode_program()
    ):
        return app
    info = source.lstat()
    if not stat.S_ISREG(info.st_mode) or (info.st_uid, info.st_gid) != (0, 0):
        return app
    api = gio()
    command = f"{VSCODE_EXECUTABLE} --force-renderer-accessibility"
    return api.AppInfo.create_from_commandline(command, "Visual Studio Code", api.AppInfoCreateFlags.NONE) or app


def _launch_entry(desktop_id: str, display_name: str, app) -> str:
    hyprland = bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"))
    keys = _app_window_keys(desktop_id, display_name, app) if hyprland else set()
    if hyprland:
        try:
            if _existing_window(keys) is not None:
                result = f"Focused {display_name}."
                return PlaybackTarget(result, "spotify") if desktop_id in APP_ALIASES["spotify"] else result
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            return f"Could not verify a unique {display_name} window. Focus it and ask again."
    if not _accessible_launch_entry(desktop_id, app).launch([], None):
        return f"Could not open {display_name}."
    if hyprland:
        try:
            confirmed = _wait_for_window(keys)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError):
            confirmed = False
        if not confirmed:
            return f"Could not confirm that {display_name} opened. Check your desktop before trying again."
    result = f"Opened {display_name}."
    if desktop_id in APP_ALIASES["spotify"]:
        return PlaybackTarget(result, "spotify")
    return result


def _browser_entry(api):
    """Verify that the desktop's HTTPS handler is actually an installed web browser."""
    defaults = []
    try:
        defaults.append(
            subprocess.check_output(
                ["/usr/bin/xdg-mime", "query", "default", "x-scheme-handler/https"],
                timeout=1,
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        )
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        default = api.AppInfo.get_default_for_uri_scheme("https")
        if default is not None:
            defaults.append(default.get_id())
    except (AttributeError, TypeError):
        pass
    for desktop_id in dict.fromkeys(defaults):
        if not isinstance(desktop_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.desktop", desktop_id):
            continue
        for directory in APP_DIRS:
            desktop = directory / desktop_id
            if not os.path.lexists(desktop):
                continue
            # Match desktop-ID precedence, including invalid or hidden overrides.
            if safe_desktop_file(desktop):
                try:
                    app = api.DesktopAppInfo.new_from_filename(str(desktop))
                    if visible(app) and _is_web_browser(app):
                        return desktop_id, app.get_name(), app
                except (TypeError, ValueError):
                    pass
            break
    return None


def _is_web_browser(app):
    return "WebBrowser" in (getattr(app, "get_categories", lambda: "")() or "").split(";")


def _app_initialism(name):
    match = re.fullmatch(r"((?:[a-z](?:\. *| *- *| +)){1,7}[a-z]\.?) +(.+)", name)
    if match:
        return " ".join(re.findall(r"[a-z]", match[1])) + " " + match[2]
    return name


def _resolve_app(name, api, *, glyph=False):
    """Return one installed entry or a descriptive failure without activating it."""
    default_browser = None
    if name in ("browser", "web browser"):
        default_browser = _browser_entry(api)
        if default_browser is None:
            return "Could not identify your default browser. Try naming the browser."
        if not glyph:
            return default_browser
    entries = []
    seen = set()
    unavailable = False
    alias_ids = APP_ALIASES.get(name, ())
    for directory in APP_DIRS:
        for desktop in sorted(directory.glob("*.desktop")):
            if desktop.name in seen:
                continue
            seen.add(desktop.name)
            id_matches = desktop.name in alias_ids or desktop.stem.casefold() == name
            if "urlhandler" in desktop.name.casefold() or not safe_desktop_file(desktop):
                unavailable |= id_matches
                continue
            name_matches = False
            try:
                app = api.DesktopAppInfo.new_from_filename(str(desktop))
                display_name = app.get_name() if app is not None else None
                valid_name = isinstance(display_name, str) and bool(display_name.strip()) and display_name.isprintable()
                name_matches = valid_name and clean(display_name) == name
                if not valid_name or not visible(app):
                    unavailable |= id_matches or name_matches
                    continue
            except Exception:
                # GIO may raise a TypeError for an unavailable TryExec
                # entry and GLib errors for broken desktop metadata.
                # Such entries must not prevent discovery of other apps.
                unavailable |= id_matches or name_matches
                continue
            entries.append((desktop.name, display_name, app))
    ambiguous = "More than one app matches that name. Please use the full app name."

    def exact_match(entry):
        entry_id, display_name, _ = entry
        return clean(display_name) == name or entry_id.removesuffix(".desktop").casefold() == name

    def verify_entry(entry, chosen_ids=()):
        if glyph:
            desktop_id, display_name, _ = entry
            label = clean(display_name)
            keys = _glyph_window_keys(*entry)
            if not keys:
                return "Could not identify a reliable window class for that application."
            for other in entries:
                if other[0] == desktop_id:
                    continue
                if (
                    clean(other[1]) == label
                    or (other[0] not in chosen_ids and exact_match(other))
                    or keys & _glyph_window_keys(*other)
                ):
                    return ambiguous
        return entry

    if default_browser is not None:
        return verify_entry(default_browser)

    # Known alternatives are ordered preferences, such as the default file manager.
    for desktop_id in APP_ALIASES.get(name, ()):
        for entry_id, display_name, app in entries:
            if entry_id == desktop_id:
                return verify_entry((entry_id, display_name, app), alias_ids)
    matches = {}
    for desktop_id, display_name, app in entries:
        if exact_match((desktop_id, display_name, app)):
            matches.setdefault(desktop_id, (display_name, app))
    if not matches and not unavailable:
        normalized = _app_initialism(name)
        # Attempt a known spelling only after checking the literal installed name.
        alias = APP_ALIASES.get(normalized, ()) if normalized != name else ()
        if name in {"bs code", "vs. code"} or normalized == "b s code":
            alias = APP_ALIASES["vs code"]
        for desktop_id, display_name, app in entries:
            if desktop_id not in alias:
                continue
            if alias == APP_ALIASES["vs code"] and clean(display_name) != "visual studio code":
                continue
            matches[desktop_id] = display_name, app
    if len(matches) != 1:
        if matches:
            return ambiguous
        if unavailable or not canonical_app_name(name):
            return f"I couldn't find an installed app called {name}."
        return MissingApp(name)
    desktop_id, (display_name, app) = next(iter(matches.items()))
    return verify_entry((desktop_id, display_name, app))


def known_app(name: str) -> bool:
    """Check a clarification reply without opening or focusing an app."""
    if not isinstance(name, str) or not canonical_app_name(name) or name in _INCOMPLETE_APP_NAME:
        return False
    try:
        return isinstance(_resolve_app(name, gio()), tuple)
    except Exception:
        return False


def glyph_entry(name: str):
    """Resolve the desktop's own visible entry without launching it."""
    return _resolve_app(name, gio(), glyph=True)


def eligible_glyph_draft_entry(entry):
    from gestures import PRIVATE

    desktop_id, display_name, app = entry
    attributes = (desktop_id, display_name, app.get_string("StartupWMClass"), app.get_executable())
    identity = " ".join(value for value in attributes if isinstance(value, str))
    categories = set((app.get_categories() or "").split(";"))
    # Some applications reinterpret insertion or disclose it to a service
    # without a submit action.
    return (
        not app.get_boolean("Terminal")
        and not categories & {"TerminalEmulator", "WebBrowser", "RemoteAccess", "InstantMessaging", "Email"}
        and not PRIVATE.search(identity)
        and not re.search(r"(?:^|[ /.-])(?:bash|zsh|fish|tmux|console|ptyxis|shell|ssh)(?:$|[ /.-])", identity, re.I)
    )


def _glyph_clients(keys):
    windows = _hypr_windows("clients")
    if not isinstance(windows, list):
        raise ValueError("Could not verify the app window inventory.")
    addresses = set()
    for window in windows:
        if not isinstance(window, dict):
            raise ValueError("Could not verify the app window inventory.")
        address = window.get("address")
        if (
            not isinstance(address, str)
            or re.fullmatch(r"0x[1-9a-f][0-9a-f]{0,15}", address, re.I) is None
            or address.casefold() in addresses
            or not isinstance(window.get("class"), str)
            or not isinstance(window.get("initialClass"), str)
            or type(window.get("pid")) is not int
            or window["pid"] < 0
        ):
            raise ValueError("Could not verify the app window inventory.")
        addresses.add(address.casefold())
    return [window for window in windows if _window_matches(window, keys)]


def glyph_foreground_identity(entry):
    """Return an identity only when one matching client is also the foreground."""
    keys = _glyph_window_keys(*entry)
    windows = _glyph_clients(keys)
    if len(windows) != 1:
        return None
    identity = _window_identity(windows[0], keys)
    if identity is not None and _window_identity(_hypr_windows("activewindow"), keys) == identity:
        return identity
    return None


def launch_glyph_entry(entry, *, check, progress, observe=None, remember_window=None):
    """Focus one existing app window or open the resolved entry through Glyph."""
    from glyph_launcher import launch

    desktop_id, display_name, app = entry
    keys = _glyph_window_keys(desktop_id, display_name, app)
    if not keys:
        raise ValueError("Could not identify a reliable window class for that application.")
    check()

    def draft_window_absent():
        check()
        windows = _glyph_clients(keys)
        check()
        return not windows

    def before_activate():
        if not draft_window_absent():
            raise ValueError("A matching app window appeared before activation.")

    def bind_activated_window(identity):
        check()
        foreground = glyph_foreground_identity(entry)
        if foreground is None or foreground != identity:
            raise ValueError("Could not verify a unique new app window at activation.")
        check()
        remember_window(identity)

    if remember_window is not None and not draft_window_absent():
        return "That app already has a window open. Open-and-draft needs a fresh app window."
    if remember_window is None and _existing_window(keys, before_focus=check, observe=observe) is not None:
        result = f"Focused {display_name}."
    else:
        callbacks = {"check": check, "progress": progress}
        if observe is not None:
            callbacks["observe"] = observe
        if remember_window is not None:
            callbacks["remember_window"] = bind_activated_window
            callbacks["before_activate"] = before_activate
        if launch(desktop_id, display_name, keys, **callbacks) is not True:
            return f"Could not confirm that {display_name} opened. Check your desktop before trying again."
        result = f"Opened {display_name}."
    (observe or check)()
    return PlaybackTarget(result, "spotify") if desktop_id in APP_ALIASES["spotify"] else result


def _launch_app(name: str) -> str:
    try:
        entry = _resolve_app(name, gio())
        return _launch_entry(*entry) if isinstance(entry, tuple) else entry
    except Exception:
        return "Could not open that app. Check that it is installed."


def search_web(query: str) -> str:
    if under_user_systemd():
        return launch_in_scope("search", query)
    return _search_web(query)


def _open_uri(url: str, success: str) -> str:
    try:
        browser = _browser_entry(gio())
        if browser is None:
            return "Could not identify your default browser. Try naming the browser."
        desktop_id, display_name, app = browser
        if app.launch_uris([url], None):
            if os.environ.get("HYPRLAND_INSTANCE_SIGNATURE"):
                keys = _app_window_keys(desktop_id, display_name, app)
                if not _wait_for_window(keys):
                    return f"Could not confirm that {display_name} opened. Check your desktop before trying again."
            return success
    except Exception:
        pass
    return "Could not open your web browser."


def _search_web(query: str) -> str:
    url = "https://www.google.com/search?" + urlencode({"q": query})
    return _open_uri(url, "Opened your web search.")


def open_site(site: str) -> str:
    if under_user_systemd():
        return launch_in_scope("site", site)
    return _open_site(site)


def _open_site(site: str) -> str:
    url = SITES.get(site)
    if not url:
        return "That site is unavailable."
    return _open_uri(url, "Opened " + site.title() + ".")


def search_youtube(query: str) -> str:
    if under_user_systemd():
        return launch_in_scope("youtube_search", query)
    return _search_youtube(query)


def _search_youtube(query: str) -> str:
    url = "https://www.youtube.com/results?" + urlencode({"search_query": query})
    return _open_uri(url, "Opened your YouTube search.")


def open_youtube_video(video_id: str) -> str:
    if under_user_systemd():
        return launch_in_scope("youtube_video", video_id)
    return _open_youtube_video(video_id)


def private_youtube_profile() -> Path | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    root = Path(runtime)
    if not root.is_absolute():
        return None
    try:
        # Require a real, private runtime directory and avoid traversing
        # symlinked ancestors or entering an existing shared profile.
        if root.resolve(strict=True) != root:
            return None
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return None
        profile = root / "freefall-youtube"
        profile.mkdir(mode=0o700, exist_ok=True)
        info = profile.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            return None
        return profile
    except (OSError, RuntimeError):
        return None


def _open_youtube_video(video_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        return "Could not identify a valid YouTube video."
    url = "https://www.youtube.com/watch?" + urlencode({"v": video_id, "autoplay": "1"})
    answer = "Opened the requested YouTube video."
    profile = private_youtube_profile()
    if profile is not None:
        try:
            process = subprocess.Popen(
                [
                    "/usr/bin/brave-browser",
                    f"--user-data-dir={profile}",
                    "--incognito",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-sync",
                    "--force-renderer-accessibility",
                    url,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            if process.poll() in (None, 0):
                return answer
        except OSError:
            pass
    return _open_uri(url, answer)


def open_youtube_channel(channel: str) -> str:
    if under_user_systemd():
        return launch_in_scope("youtube_channel", channel)
    return _open_youtube_channel(channel)


def _open_youtube_channel(channel: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", channel):
        return "Could not identify a valid YouTube channel."
    return _open_uri(f"https://www.youtube.com/@{channel}/videos", "Opened the requested YouTube channel.")


def browser_intent(text: str) -> tuple[str, str] | None:
    """Parse explicit allowlisted site and search requests without side effects."""
    value = clean(text)
    match = re.fullmatch(r"(?:open|launch|start) (?:the )?(youtube music|youtube|gmail|github)", value)
    if match:
        return "site", match[1]
    match = re.fullmatch(r"search youtube for (.{1,250})", value)
    if not match:
        match = re.fullmatch(r"search (?:for )?(.{1,250}) on youtube", value)
    if match:
        return "youtube_search", match[1]
    match = re.fullmatch(r"(?:open|launch|start) (?:(?:my|the) )?(?:web )?browser and search for (.{1,250})", value)
    if match:
        return "search", match[1]
    match = re.fullmatch(r"(?:search(?: (?:the web|google|online))? for|google) (.{1,250})", value)
    if match:
        return "search", match[1]
    return None


def is_browser_search(text: str) -> bool:
    intent = browser_intent(text)
    return intent is not None and intent[0] in ("search", "youtube_search")


def time_or_date(text: str) -> str | None:
    """Answer an exact local time or date request without other action handlers."""
    value = clean(text)
    if value in ("what time is it", "what is the time", "tell me the time", "current time", "time"):
        return datetime.now().strftime("It's %I:%M %p.").replace(" 0", " ")
    if value in (
        "what is the date",
        "what's the date",
        "what day is it",
        "what is today's date",
        "today's date",
        "date",
    ):
        return datetime.now().strftime("Today is %A, %d %B %Y.")
    return None


def perform(text: str) -> str | None:
    """Handle explicit local intents, returning None for other requests."""
    value = clean(text)
    if not value:
        return None
    if answer := time_or_date(text):
        return answer
    if value in ("mute", "mute volume", "mute sound", "mute audio", "mute speakers"):
        return run(["/usr/bin/wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "1"], "Muted your speakers.")
    if value in ("unmute", "unmute volume", "unmute sound", "unmute audio", "unmute speakers"):
        return run(["/usr/bin/wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], "Unmuted your speakers.")
    for subject in ("volume", "brightness"):
        if subject == "volume":
            prefixes = ["/usr/bin/wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@"]
            bounds = (0, 100)
        else:
            prefixes = ["/usr/bin/brightnessctl", "set"]
            bounds = (10, 100)
        match = re.fullmatch(rf"(?:set |turn )?(?:the )?{subject} (?:to )?([a-z0-9 -]+?)(?: ?(?:percent|%))?", value)
        if match:
            amount = number(match[1])
            if amount is not None:
                if not bounds[0] <= amount <= bounds[1]:
                    return f"Choose a {subject} between {bounds[0]} and {bounds[1]} percent."
                return run([*prefixes, f"{amount}%"], f"Set {subject} to {amount} percent.")
        match = re.fullmatch(
            rf"(?:(increase|raise|decrease|lower|turn up|turn down) (?:the )?{subject}|(?:turn )?(?:the )?{subject} (up|down))(?: by ([a-z0-9 -]+?)(?: ?(?:percent|%))?)?",
            value,
        )
        if match:
            direction = "-" if (match[1] or match[2]) in ("decrease", "lower", "turn down", "down") else "+"
            amount = number(match[3]) if match[3] is not None else 10
            if amount is None or not 1 <= amount <= 50:
                return "Choose an adjustment between 1 and 50 percent."
            if subject == "volume":
                return run([*prefixes, f"{amount}%{direction}"], "Adjusted volume.")
            # brightnessctl's --min-value uses hardware units, so inspect
            # current and maximum before calculating a bounded percentage.
            try:
                current = int(subprocess.check_output(["/usr/bin/brightnessctl", "get"], timeout=4))
                maximum = int(subprocess.check_output(["/usr/bin/brightnessctl", "max"], timeout=4))
                if maximum <= 0:
                    raise ValueError
            except (OSError, subprocess.SubprocessError, ValueError):
                return "Could not read the current screen brightness."
            percentage = round(current * 100 / maximum) + (amount if direction == "+" else -amount)
            percentage = min(100, max(10, percentage))
            return run([*prefixes, f"{percentage}%"], f"Set brightness to {percentage} percent.")
    intent = browser_intent(value)
    if intent:
        action, argument = intent
        return {"site": open_site, "search": search_web, "youtube_search": search_youtube}[action](argument)
    match = re.fullmatch(r"(?:switch to|focus|bring up) (?:the )?([\w .-]{1,80})", value)
    if match and not re.search(r"\b(?:tab|button|field|control|menu|link|and|then|with|to)\b", match[1]):
        return focus_app(match[1].removesuffix(" app").strip())
    if name := launch_target(text):
        if name in SITES:
            return open_site(name)
        return launch_app(name)
    return None


def scope_launch() -> int:
    try:
        request = json.loads(sys.stdin.read(4096))
        action, argument = request["action"], request["argument"]
        if (
            action not in ("app", "search", "site", "youtube_search", "youtube_video", "youtube_channel")
            or not isinstance(argument, str)
            or not 1 <= len(argument) <= 250
        ):
            return 2
    except (ValueError, TypeError, KeyError):
        return 2
    # Keep the result pipe only in this helper. Spawned applications should
    # neither write to it nor leave it open until their windows close.
    response_fd = os.dup(sys.stdout.fileno())  # Non-inheritable in Python.
    try:
        with open(os.devnull, "r+b") as devnull:
            for fd in (0, 1, 2):
                os.dup2(devnull.fileno(), fd)
        handler = {
            "app": _launch_app,
            "search": _search_web,
            "site": _open_site,
            "youtube_search": _search_youtube,
            "youtube_video": _open_youtube_video,
            "youtube_channel": _open_youtube_channel,
        }[action]
        result = handler(argument)
        with os.fdopen(response_fd, "w", encoding="utf-8") as response:
            response_fd = -1
            if isinstance(result, PlaybackTarget):
                result = {"text": str(result), "player": result.player}
            elif (
                isinstance(result, MissingApp)
                and action == "app"
                and result.name == argument
                and canonical_app_name(argument)
            ):
                result = {"text": str(result), "missing_app": result.name}
            json.dump(result, response, ensure_ascii=False)
        return 0
    finally:
        if response_fd >= 0:
            os.close(response_fd)


if __name__ == "__main__":
    sys.exit(scope_launch() if sys.argv[1:] == ["--scope-launch"] else 2)
