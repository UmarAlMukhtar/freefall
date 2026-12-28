#!/usr/bin/env python3
"""Freefall prompt window for Linux (GTK 4).

`Freefall.AppImage prompt` runs this with the system Python, which has
PyGObject; the bundled Python does not. AppRun sets FREEFALL_PY (the bundled
brain Python) and FREEFALL_CLIENT (freefall-linux).

The window starts its own brain on a free loopback port, using the selected
local model or ChatGPT through the Codex CLI with gpt-6-luna. The brain exits
with the window. It gets FREEFALL_EXIT_WITH_APP=1
and a stdin pipe that closes when this process ends, even on a crash. Each
question starts a separate client run. The default is a full-screen dry run.
Private Background mode is optional and can act inside the selected app.
Screen capture starts when the user asks.
"""

import collections
import json
import math
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

BRAIN_CODE = "import sys; from freefall.cli import main; sys.argv[0] = 'freefall-brain'; sys.exit(main())"
LOGIN_CODE = (
    "from freefall.config import load_config; from freefall.providers import chatgpt as c; "
    "p = c.find_codex(load_config()); print(c.login_status(p) if p else 'missing')"
)
CHATGPT_PROVIDER = "chatgpt:gpt-6-luna"
LOCAL_PROVIDER = "desk-local:qwen3-vl-2b"
BACKEND_ENV = "FREEFALL_ASSISTANT_BACKEND"
PROVIDER = LOCAL_PROVIDER if os.environ.get(BACKEND_ENV) == "local" else CHATGPT_PROVIDER


def assistant_backend() -> str:
    backend = os.environ.get(BACKEND_ENV, "chatgpt")
    if backend not in {"local", "chatgpt"}:
        raise ValueError("Invalid Freefall assistant backend. Choose local or chatgpt.")
    return backend


def local_backend() -> bool:
    return assistant_backend() == "local"


def assistant_name() -> str:
    return "the local model" if local_backend() else "ChatGPT"


def provider_note(private: bool = False) -> str:
    try:
        if local_backend():
            return (
                "The selected app’s screenshot and accessible text stay on this computer when you ask."
                if private
                else "When you ask, Freefall processes screenshots on this computer."
            )
    except ValueError:
        return "Invalid Freefall assistant backend. Choose local or chatgpt."
    return (
        "The selected app’s screenshot and accessible text go to ChatGPT when you ask."
        if private
        else PROVIDER_NOTE
    )
READY = "brain listening on "
SECONDS = 120  # one question; Codex can take a while to answer
HOSTED_NONE = "hosted services: none, the brain's planner, safety check and speech-to-text stay on this computer"
HOSTED_TO = "hosted services the brain sends screen, text or audio to: "
BRAIN_VERIFIED = "brain verified: it is the brain this launch started"
NO_SCREEN_SENT = "connected, no screen sent (no --text: connection check only)"
CONSENT_NEEDED = "needs your yes before the first frame"
RECIPIENT = re.compile(r"(.+) \((planner|safety check|speech-to-text)(?:, (?:planner|safety check|speech-to-text))*\)")

PROVIDER_NOTE = "When you ask, Freefall sends screenshots of your selected screen to ChatGPT through Codex."
LOGIN_PROBLEMS = {
    "signed-out": "Codex is not signed in. Run `codex login` in a terminal, then close this window and open Freefall again.",
    "missing": "Freefall needs the Codex CLI. Install it, run `codex login`, then close this window and open Freefall again.",
}
CLOSING = ("stopped: ", "released: ")  # the client's last lines, after the replies
COMMAND_RESULT = re.compile(r"c_\d{12} ok=(true|false)(?: (.*))?")
STOP_PROMPT = re.compile(
    r"Your desktop did not say which keys stop Freefall\. Press your stop shortcut once now to confirm it "
    r"\(waiting (\d+) s\)\. On Hyprland, bind keys to the global shortcut [^\s:]+:freefall-stop\."
)
STOP_CONFIRMED = "stop shortcut confirmed"
STOP_TIMEOUT = re.compile(r"the stop shortcut was not pressed within \d+ s")
TASK_FAILED = re.compile(r"\btask \S+ [\w-]+: (.+)")  # error, timeout, refused, max_turns, ...


def free_port() -> int:
    """A loopback port nothing listens on right now."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def brain_argv(py: str, port: int, demo: bool = False) -> list[str]:
    local = local_backend()
    provider = "fake:demo" if demo else LOCAL_PROVIDER if local else CHATGPT_PROVIDER
    args = [py, "-I", "-c", BRAIN_CODE, "serve", "--host", "127.0.0.1", "--port", str(port), "--provider", provider, "--decider", "local", "--only-named-hosted"]
    if local:
        args.extend(["--stt", "off"])
    return args


def client_argv(client: str, port: int, text: str | None = None, private: str = "") -> list[str]:
    args = [client, "--brain", f"ws://127.0.0.1:{port}/v1/session"]
    if text is None:
        return args
    args.extend(["--text", text, "--seconds", str(SECONDS)])
    if private:
        args.extend(["--mode", "background", "--private", private])
    return args


def recipients_from_probe(stdout: str) -> list[str] | None:
    """Names reported by the verified local brain during a connection-only check.

    Match the client's actual disclosure format, including routed model
    names with parentheticals. Missing or ambiguous disclosures fail closed.
    """
    lines = stdout.splitlines()
    disclosures = [line for line in lines if line == HOSTED_NONE or line.startswith(HOSTED_TO)]
    if BRAIN_VERIFIED not in lines or NO_SCREEN_SENT not in lines or len(disclosures) != 1:
        return None
    disclosure = disclosures[0]
    if disclosure == HOSTED_NONE:
        return []
    recipients = []
    for part in disclosure[len(HOSTED_TO):].split("; "):
        match = RECIPIENT.fullmatch(part)
        if not match or not match[1].strip() or match[1] != match[1].strip():
            return None
        recipients.append(match[1])
    return recipients


def consent_path() -> Path:
    return Path.home() / ".freefall" / "client-consent.json"


def accepted_recipients(path: Path) -> set[str] | None:
    """Read the same consent format as the client's Gate. Invalid means unaccepted."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    accepted = data.get("accepted") if isinstance(data, dict) else None
    if not isinstance(accepted, list) or not all(isinstance(name, str) for name in accepted):
        return None
    return set(accepted)


def needs_consent(recipients: list[str], accepted: set[str] | None) -> bool:
    return accepted is None or not set(recipients).issubset(accepted)


def remember_consent(recipients: list[str], path: Path) -> None:
    """Record only the named recipients approved by an explicit GTK button click."""
    accepted = (accepted_recipients(path) or set()).union(recipients)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            json.dump({"accepted": sorted(accepted)}, f)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def consent_question(recipients: list[str], accepted: set[str] | None, private: str) -> str:
    whom = ", ".join(recipients) if recipients else "the brain on this computer (no hosted service)"
    shared = "the selected app’s screenshot and accessible text" if private else "your selected screen’s screenshot"
    question = f"During this request, Freefall sends {shared} and your question to {whom}."
    if accepted is not None:
        added = [name for name in recipients if name not in accepted]
        if added:
            question += f" New recipients since your last approval: {', '.join(added)}."
    return question + " No screen is shared before you accept. Accepting remembers the named recipients for future requests."


def dictate_argv(py: str, mic: str = "") -> list[str]:
    argv = [py, "-I", str(Path(__file__).resolve().with_name("dictate.py"))]
    if mic:
        argv.extend(["--mic", mic])
    return argv


def read_json_list(stdout: str) -> list:
    try:
        data = json.loads(stdout)
    except (ValueError, TypeError):
        return []
    return data if isinstance(data, list) else []


def parse_microphones(stdout: str) -> list[tuple[str, str, bool]]:
    """Present the helper's input-source list, skipping malformed entries."""
    microphones = {}
    for obj in read_json_list(stdout):
        if not isinstance(obj, dict):
            continue
        name, description, default = (obj.get(key) for key in ("name", "description", "default"))
        if (isinstance(name, str) and name.strip() and "\0" not in name
                and isinstance(description, str) and description.strip() and "\0" not in description
                and isinstance(default, bool)):
            microphones.setdefault(name, (name, description, default))
    return list(microphones.values())


def running_apps(stdout: str, own_pid: int) -> list[tuple[str, int]]:
    """Only display mapped Hyprland app classes and process IDs."""
    apps = {}
    for obj in read_json_list(stdout):
        if not isinstance(obj, dict) or obj.get("mapped") is not True or obj.get("hidden", False):
            continue
        pid, app_class = obj.get("pid"), obj.get("class")
        if type(pid) is not int or pid <= 0 or pid == own_pid:
            continue
        if not isinstance(app_class, str) or not app_class.strip() or "\0" in app_class:
            continue
        apps.setdefault(pid, app_class)
    return sorted(((label, pid) for pid, label in apps.items()), key=lambda row: (row[0].casefold(), row[1]))


def read_local_list(argv: list[str], parse):
    """Run a short read-only query for a GTK picker in a worker thread."""
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              text=True, env=child_env(), timeout=5)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return []
    return parse(proc.stdout) if proc.returncode == 0 else []


def apply_dictation(existing: str, transcript: str, selection: tuple) -> tuple[str, int, int]:
    """Replace selected text or append, returning the new transcript's bounds."""
    if selection:
        start, end = sorted(selection)
        if start != end:
            return existing[:start] + transcript + existing[end:], start, start + len(transcript)
    separator = " " if existing and not existing[-1].isspace() else ""
    start = len(existing) + len(separator)
    return existing + separator + transcript, start, start + len(transcript)


def dictation_status(line: str, held: bool = False) -> str | None:
    message = {
        "mic:ready": "Listening… Speak now, then click Finish dictation.",
        "mic:quiet": "Listening… The microphone is quiet. If you’re speaking, check the input volume.",
        "mic:signal": "Listening… Sound detected. Click Finish dictation when you’re done.",
        "mic:transcribing": "Transcribing on this computer…",
    }.get(line.strip())
    if held and message:
        return (message.replace("then click Finish dictation", "then release Ctrl+Space")
                .replace("Click Finish dictation when you’re done", "Release Ctrl+Space when you’re done"))
    return message


def login_problem(state: str) -> str | None:
    """None when Codex can answer, else what the user must do."""
    return LOGIN_PROBLEMS.get(state.strip())


def stopped_by_user(stdout: str) -> bool:
    """The user's stop shortcut (Esc twice) ended the run; the client still exits 0."""
    return any(line.startswith("stopped: ") for line in stdout.splitlines())


def answer_text(stdout: str) -> str:
    """The model's replies. The client prints each reply once after `say: `,
    so a reply with line breaks goes on over lines with no prefix."""
    lines = stdout.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("say: ")), len(lines))
    said = [line[5:] if line.startswith("say: ") else line for line in lines[start:]]
    while said and said[-1].startswith(CLOSING):
        said.pop()
    return "\n".join(said)


def error_text(stderr: str) -> str:
    """The client's `error: ` line, or its last line when it failed early."""
    lines = [line for line in stderr.splitlines() if line.strip()]
    errors = [line[7:] for line in lines if line.startswith("error: ")]
    return errors[-1] if errors else (lines[-1] if lines else "")


def client_output(proc, on_stderr):
    """Drain both pipes while forwarding status messages as they arrive."""
    stdout = []

    def read_stdout():
        stdout.append(proc.stdout.read())

    reader = threading.Thread(target=read_stdout)
    reader.start()
    stderr = []
    for line in proc.stderr:
        stderr.append(line)
        on_stderr(line.rstrip(), time.monotonic())
    reader.join()
    proc.wait()
    return "".join(stdout), "".join(stderr)


def command_failure(stdout: str) -> str:
    """The command outcomes are printed before the replies and session log."""
    failure = None
    for line in stdout.splitlines():
        if line.startswith(("say: ", "log: ", "stopped: ", "released: ")):
            break
        if match := COMMAND_RESULT.fullmatch(line.rstrip()):
            failure = (match[2] or "") if match[1] == "false" else None
    if failure is None:
        return ""
    if failure.startswith("bad_command: background mode on Linux acts on elements only"):
        return "Background mode can only use accessible controls in the selected app. Try asking for its named buttons."
    if failure.startswith("bad_command: the element has no press action"):
        return "The selected control has no accessible press action."
    if failure.startswith("bad_command: the element has no action"):
        return "The selected control has no accessible action."
    if failure == "stale_target":
        return "The selected control changed before Freefall could act. Try again with that window visible."
    if failure in {"safety_refused", "confirmation_required", "denied"}:
        return "Freefall’s safety checks blocked the command."
    if failure in {"no_target_app", "no_elements", "no_element_table"}:
        return "Freefall could not find a usable accessibility target in the selected app."
    return "The client refused the command."


def command_summary(stdout: str, background: bool) -> str:
    count = 0
    for line in stdout.splitlines():
        if line.startswith(("say: ", "log: ")):
            break
        if re.fullmatch(r"\S+ ok=true(?:\s+.*)?", line):
            count += 1
    if count == 0:
        return "Freefall returned no answer or commands."
    commands = "1 command" if count == 1 else f"{count} commands"
    if background:
        return f"Freefall completed {commands} in Background mode."
    return f"Dry run complete. Freefall previewed {commands}. Nothing on your screen changed."


def brain_error(lines) -> str:
    """The brain's last failure reason (a refused model, an expired Codex
    sign-in, a time limit), cut short; the client only says the task stopped."""
    for line in reversed(list(lines)):
        if m := TASK_FAILED.search(line):
            return m[1][:300]
        if "error: " in line:
            return line.split("error: ", 1)[1][:300]
    return ""


def child_env() -> dict[str, str]:
    env = dict(os.environ, PYTHONNOUSERSITE="1")
    env.pop("FREEFALL_OWNER_TOKEN", None)
    env.pop("FREEFALL_OWNER_BRAIN", None)
    return env


class Brain:
    """The window's own brain. `start` blocks until it listens or fails."""

    def __init__(self, py: str, demo: bool = False):
        self.py = py
        self.demo = demo
        self.visual_action = False
        self.port = 0
        self.token = ""
        self.lock = threading.Lock()
        self.closed = False
        self.proc: subprocess.Popen | None = None
        self.lines: collections.deque[str] = collections.deque(maxlen=50)

    def client_env(self) -> dict[str, str]:
        env = child_env()
        if self.token and self.port:
            env["FREEFALL_OWNER_TOKEN"] = self.token
            env["FREEFALL_OWNER_BRAIN"] = f"ws://127.0.0.1:{self.port}/v1/session"
        return env

    def start(self, timeout: float = 30) -> str | None:
        """None when ready, else why it did not start."""
        try:
            local = local_backend()
        except ValueError as exc:
            return str(exc)
        with self.lock:
            if self.closed:
                return "Freefall closed before the brain started."
            self.port = free_port()
            self.token = secrets.token_hex(32)
            env = dict(child_env(), FREEFALL_EXIT_WITH_APP="1", FREEFALL_OWNER_TOKEN=self.token)
            if self.visual_action and not local:
                env.setdefault("FREEFALL_CODEX_EFFORT", "medium")
            self.proc = subprocess.Popen(
                brain_argv(self.py, self.port, self.demo),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
            )
        out = self.lines
        ready = threading.Event()

        def read():
            assert self.proc and self.proc.stdout
            for line in self.proc.stdout:
                out.append(line.rstrip())
                if line.startswith(READY):
                    ready.set()
            ready.set()  # exited

        threading.Thread(target=read, daemon=True).start()
        ready.wait(timeout)
        if self.proc.poll() is None and any(line.startswith(READY) for line in out):
            return None
        self.stop()
        return out[-1] if out else "the brain did not start"

    def stop(self) -> None:
        with self.lock:
            if self.closed:
                return
            self.closed = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if self.proc:  # SIGTERM skips the brain's own cleanup of its control socket
            (Path.home() / ".freefall" / f"control-{self.port}.sock").unlink(missing_ok=True)
        self.token = ""


def main() -> int:
    py, client = os.environ.get("FREEFALL_PY"), os.environ.get("FREEFALL_CLIENT")
    if not py or not client:
        print("run this through the AppImage: Freefall.AppImage prompt", file=sys.stderr)
        return 2
    try:
        import gi

        gi.require_version("Gtk", "4.0")
        from gi.repository import Gdk, GLib, Gtk, Pango
    except (ImportError, ValueError):
        print(
            "The prompt window needs GTK 4 and PyGObject (Fedora packages gtk4 and python3-gobject).",
            file=sys.stderr,
        )
        return 1

    demo = os.environ.get("FREEFALL_DEMO") == "1"
    wayland = os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland" or bool(os.environ.get("WAYLAND_DISPLAY"))
    brain = Brain(py, demo)
    state = {"run": None, "dictate": None, "ready": False, "login_ok": False}
    app = Gtk.Application(application_id="ai.freefall.app.Demo" if demo else "ai.freefall.app")

    def activate(app):
        if app.get_active_window():  # launched again: one window, one brain
            app.get_active_window().present()
            return
        win = Gtk.ApplicationWindow(
            application=app, title="Freefall Demo" if demo else "Freefall", default_width=520, default_height=420,
        )
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        for side in ("top", "bottom", "start", "end"):
            getattr(box, f"set_margin_{side}")(16)
        header = Gtk.Box(spacing=8)
        script = Path(__file__).resolve()
        icon_paths = (
            script.with_name("freefall.svg"),
            script.parents[3] / "freefall.svg",
            Path.home() / ".local/share/icons/hicolor/scalable/apps/ai.freefall.app.svg",
        )
        icon_path = next((path for path in icon_paths if path.is_file()), None)
        if icon_path is not None:
            icon = Gtk.Image.new_from_file(str(icon_path))
            icon.set_pixel_size(28)
            header.append(icon)
        else:
            theme = Gtk.IconTheme.get_for_display(win.get_display())
            if theme.has_icon("ai.freefall.app"):
                icon = Gtk.Image.new_from_icon_name("ai.freefall.app")
                icon.set_pixel_size(28)
                header.append(icon)
        title = Gtk.Label(label=win.get_title(), xalign=0, hexpand=True)
        title.add_css_class("title-2")
        header.append(title)
        mode = Gtk.Label(label="Dry run")
        mode.add_css_class("dim-label")
        header.append(mode)
        note = Gtk.Label(label="Offline demo. Screenshots stay on this computer." if demo else provider_note(), wrap=True, xalign=0)
        note.add_css_class("dim-label")
        background = Gtk.CheckButton(label="Allow actions in one app")
        background.set_visible(not demo)
        target = Gtk.Entry(placeholder_text="App name or pid:1234", hexpand=True, visible=False)
        choose_app = Gtk.MenuButton(label="Choose app", sensitive=False)
        app_popover = Gtk.Popover()
        app_choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        app_popover.set_child(Gtk.ScrolledWindow(
            child=app_choices, propagate_natural_height=True, propagate_natural_width=True,
            max_content_height=240, hscrollbar_policy=Gtk.PolicyType.NEVER,
        ))
        choose_app.set_popover(app_popover)
        open_calculator = Gtk.Button(label="Open Calculator", sensitive=False)
        chosen_app = Gtk.Label(xalign=0, hexpand=True, max_width_chars=30, ellipsize=Pango.EllipsizeMode.END)
        app_row = Gtk.Box(spacing=8, visible=False)
        for widget in (choose_app, chosen_app, open_calculator):
            app_row.append(widget)
        warning = Gtk.Label(
            label=(
                "Freefall can act in the selected app. On Hyprland, wait for the countdown, then press "
                "Super+Shift+F11 once to confirm and again to stop. On X11, press Esc twice. "
                "You can also click Stop."
            ),
            wrap=True, xalign=0, visible=False,
        )
        consent_label = Gtk.Label(wrap=True, xalign=0)
        consent_accept = Gtk.Button(label="Accept and continue")
        consent_cancel = Gtk.Button(label="Cancel")
        consent_buttons = Gtk.Box(spacing=8)
        consent_buttons.append(consent_accept)
        consent_buttons.append(consent_cancel)
        consent_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        consent_box.append(consent_label)
        consent_box.append(consent_buttons)
        dictate = Gtk.Button(label="Dictate", sensitive=False, focus_on_click=False)
        entry = Gtk.Entry(placeholder_text="Ask about your screen", sensitive=False)
        ask = Gtk.Button(label="Ask", sensitive=False)
        ask.add_css_class("suggested-action")
        stop = Gtk.Button(label="Stop", sensitive=False)
        row = Gtk.Box(spacing=8)
        entry.set_hexpand(True)
        for w in (entry, dictate, ask, stop):
            row.append(w)
        mic_button = Gtk.MenuButton(label="Microphone", sensitive=False)
        mic_popover = Gtk.Popover()
        mic_choices = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        mic_popover.set_child(Gtk.ScrolledWindow(
            child=mic_choices, propagate_natural_height=True, propagate_natural_width=True,
            max_content_height=240, hscrollbar_policy=Gtk.PolicyType.NEVER,
        ))
        mic_button.set_popover(mic_popover)
        mic_label = Gtk.Label(label="System default", hexpand=True, xalign=0,
                              max_width_chars=24, ellipsize=Pango.EllipsizeMode.END)
        mic_row = Gtk.Box(spacing=8)
        mic_row.append(mic_button)
        mic_row.append(mic_label)
        shortcut_hint = Gtk.Label(label="Hold Ctrl+Space to talk · Enter to ask", wrap=True, xalign=0)
        shortcut_hint.add_css_class("dim-label")
        spinner = Gtk.Spinner()
        status = Gtk.Label(label="Starting Freefall…", wrap=True, xalign=0, hexpand=True)
        status_row = Gtk.Box(spacing=8)
        status_row.append(spinner)
        status_row.append(status)
        answer = Gtk.TextView(
            editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
            top_margin=12, bottom_margin=12, left_margin=12, right_margin=12,
            pixels_below_lines=3,
        )
        answer.get_buffer().set_text(
            "Try asking “What’s on my screen?” Freefall starts in Dry run. "
            "Enable Allow actions in one app to use the selected app."
            if not demo else "Try asking “What’s on my screen?”"
        )
        scroll = Gtk.ScrolledWindow(vexpand=True, child=answer)
        for w in (header, note, row, mic_row, shortcut_hint, background, app_row, target,
                  warning, consent_box, status_row, scroll):
            box.append(w)
        win.set_child(box)

        stop_timer = None
        pending_consent = None
        selected_mic = ""
        selected_app_pid = ""
        microphone_refresh = False
        app_refresh = False

        def clear_choices(container):
            while child := container.get_first_child():
                container.remove(child)

        def choice_button(label, callback, tooltip=None):
            widget = Gtk.Button()
            caption = Gtk.Label(label=label, xalign=0, max_width_chars=34, ellipsize=Pango.EllipsizeMode.END)
            widget.set_child(caption)
            widget.set_tooltip_text(tooltip or label)
            widget.connect("clicked", callback)
            return widget

        def show_microphones(sources):
            nonlocal microphone_refresh
            microphone_refresh = False
            clear_choices(mic_choices)
            default = next((desc for _, desc, is_default in sources if is_default), "")
            default_label = "System default" + (f" ({default})" if default else "")

            def select(name, label):
                nonlocal selected_mic
                selected_mic = name
                mic_label.set_label(label)
                mic_label.set_tooltip_text(label)
                mic_popover.popdown()

            mic_choices.append(choice_button(default_label, lambda _: select("", default_label)))
            for name, description, _ in sources:
                mic_choices.append(choice_button(description, lambda _, n=name, desc=description: select(n, desc)))
            if not sources:
                mic_choices.append(Gtk.Label(label="No input devices found. Open this list to retry.", wrap=True,
                                             max_width_chars=34, xalign=0))
            if not selected_mic:
                mic_label.set_label(default_label)
                mic_label.set_tooltip_text(default_label)
            elif selected := next((desc for name, desc, _ in sources if name == selected_mic), ""):
                mic_label.set_label(selected)
                mic_label.set_tooltip_text(selected)
            else:
                mic_label.set_label("Selected microphone unavailable")
                mic_label.set_tooltip_text("Select an available microphone or System default.")

        def refresh_microphones(*_):
            nonlocal microphone_refresh
            if microphone_refresh:
                return
            microphone_refresh = True
            clear_choices(mic_choices)
            mic_choices.append(Gtk.Label(label="Looking for microphones…"))

            def scan():
                sources = read_local_list([*dictate_argv(py), "--list-mics"], parse_microphones)
                GLib.idle_add(show_microphones, sources)

            threading.Thread(target=scan, daemon=True).start()

        def manual_target_changed(*_):
            nonlocal selected_app_pid
            if target.get_text() != selected_app_pid:
                selected_app_pid = ""
                chosen_app.set_label("")
                chosen_app.set_tooltip_text("")

        def show_apps(targets):
            nonlocal app_refresh
            app_refresh = False
            clear_choices(app_choices)

            def select(label, pid):
                nonlocal selected_app_pid
                selected_app_pid = f"pid:{pid}"
                target.set_text(selected_app_pid)
                chosen_app.set_label(label)
                chosen_app.set_tooltip_text(f"{label} ({pid})")
                app_popover.popdown()

            for label, pid in targets:
                app_choices.append(choice_button(f"{label} ({pid})",
                                                 lambda _, name=label, process=pid: select(name, process)))
            if not targets:
                app_choices.append(Gtk.Label(label="No running apps found. Enter an app name or PID below.",
                                             wrap=True, max_width_chars=32, xalign=0))

        def refresh_apps(*_):
            nonlocal app_refresh
            if app_refresh:
                return
            app_refresh = True
            clear_choices(app_choices)
            app_choices.append(Gtk.Label(label="Looking for running apps…"))

            def scan():
                targets = read_local_list(["hyprctl", "-j", "clients"],
                                          lambda stdout: running_apps(stdout, os.getpid()))
                GLib.idle_add(show_apps, targets)

            threading.Thread(target=scan, daemon=True).start()

        def launch_calculator(*_):
            try:
                subprocess.Popen(
                    ["/usr/bin/gnome-calculator"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    env=dict(child_env(), GTK_A11Y="atspi", NO_AT_BRIDGE="0"),
                )
            except OSError:
                status.set_label("Could not open Calculator. Install GNOME Calculator or choose another app.")
                return
            target.set_text("gnome-calculator")
            chosen_app.set_label("Calculator")
            status.set_label("Calculator selected. Enter your question, then Ask.")

        def clear_stop_timer():
            nonlocal stop_timer
            if stop_timer is not None:
                GLib.source_remove(stop_timer)
                stop_timer = None
            status.remove_css_class("warning")

        def idle(ready_to_ask: bool, text: str):
            clear_stop_timer()
            consent_box.set_visible(False)
            spinner.stop()
            status.set_label(text)
            entry.set_sensitive(ready_to_ask)
            ask.set_sensitive(ready_to_ask)
            stop.set_sensitive(False)
            dictate.set_sensitive(ready_to_ask)
            dictate.set_label("Dictate")
            background.set_sensitive(ready_to_ask)
            target.set_sensitive(ready_to_ask)
            mic_button.set_sensitive(ready_to_ask)
            choose_app.set_sensitive(ready_to_ask)
            open_calculator.set_sensitive(ready_to_ask)
            if ready_to_ask:
                entry.grab_focus()

        def check_ready():
            if state["ready"] and state["login_ok"]:
                idle(True, "Ready. Freefall looks only after you ask.")

        def on_login(problem):
            if problem:
                idle(False, problem)
            else:
                state["login_ok"] = True
                check_ready()

        def on_brain(problem):
            if problem:
                if local_backend():
                    idle(False, "Freefall could not start. Check that your local model server is running.")
                else:
                    idle(False, f"Freefall could not start: {problem}")
            else:
                state["ready"] = True
                check_ready()

        def startup():
            problem = None
            try:
                local = local_backend()
            except ValueError as exc:
                GLib.idle_add(on_login, str(exc))
                return
            if not demo and not local:
                try:
                    r = subprocess.run([py, "-I", "-c", LOGIN_CODE], capture_output=True, text=True, env=child_env(), timeout=15)
                    problem = login_problem(r.stdout) if r.returncode == 0 else "Could not check the Codex sign-in."
                except (OSError, subprocess.TimeoutExpired):
                    problem = "Could not check the Codex sign-in."
            GLib.idle_add(on_login, problem)
            if not problem:
                try:
                    GLib.idle_add(on_brain, brain.start())
                except OSError as exc:
                    GLib.idle_add(on_brain, str(exc))

        def on_done(stdout, stderr, code, private):
            text = answer_text(stdout)
            if stopped_by_user(stdout):
                idle(True, "Stopped.")
            elif code and CONSENT_NEEDED in stderr:
                idle(True, "The recipients changed or approval could not be verified. Ask again to review consent.")
            elif code and private and STOP_TIMEOUT.search(stderr):
                idle(
                    True,
                    "Freefall did not receive the stop shortcut. Retry, share the app window and press "
                    "Super+Shift+F11 when prompted. If F11 controls a laptop function, hold Fn too.",
                )
            elif why := command_failure(stdout):
                idle(True, f"A command did not complete. {why}")
            elif code:
                why = brain_error(brain.lines) or error_text(stderr) or "The client stopped."
                idle(True, f"Failed. {why}")
            else:
                idle(True, "Ready for another question.")
                entry.select_region(0, -1)
                text = text or command_summary(stdout, bool(private))
            answer.get_buffer().set_text(text)

        def run_done(proc, stdout, stderr, private):
            if state["run"] is proc:
                state["run"] = None
                on_done(stdout, stderr, proc.returncode, private)

        def client_status(proc, line, received_at):
            if state["run"] is not proc:
                return
            if match := STOP_PROMPT.fullmatch(line):
                nonlocal stop_timer
                clear_stop_timer()
                deadline = received_at + int(match[1])
                status.add_css_class("warning")

                def tick():
                    nonlocal stop_timer
                    if state["run"] is not proc:
                        stop_timer = None
                        return GLib.SOURCE_REMOVE
                    seconds = max(0, math.ceil(deadline - time.monotonic()))
                    status.set_label(
                        f"Press Super+Shift+F11 now ({seconds}s). The first press confirms the shortcut. "
                        "Press it again to stop Freefall."
                    )
                    if not seconds:
                        stop_timer = None
                        return GLib.SOURCE_REMOVE
                    return GLib.SOURCE_CONTINUE

                if tick():
                    stop_timer = GLib.timeout_add(250, tick)
            elif line == STOP_CONFIRMED:
                clear_stop_timer()
                status.set_label("Stop shortcut confirmed. Freefall can now act in the selected app.")

        def wait_run(proc, private):
            def on_stderr(line, received_at):
                if private and (line == STOP_CONFIRMED or STOP_PROMPT.fullmatch(line)):
                    GLib.idle_add(client_status, proc, line, received_at)

            stdout, stderr = client_output(proc, on_stderr)
            GLib.idle_add(run_done, proc, stdout, stderr, private)

        def begin_request(text, private):
            idle(False, "")
            stop.set_sensitive(True)
            spinner.start()
            if wayland and private:
                status.set_label("Waiting for window sharing. Select the target app and click Allow.")
            elif wayland:
                status.set_label("Working… If the screen picker opens, choose a screen and click Allow.")
            else:
                status.set_label("Working…")
            answer.get_buffer().set_text("")
            brain.lines.clear()
            try:
                proc = subprocess.Popen(
                    client_argv(client, brain.port, text, private), stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=brain.client_env(),
                )
            except OSError as exc:
                idle(True, f"Could not start the Freefall client. {exc}")
                return
            state["run"] = proc
            threading.Thread(target=wait_run, args=(proc, private), daemon=True).start()

        def probe_done(proc, stdout, stderr, text, private):
            nonlocal pending_consent
            if state["run"] is not proc:
                return
            state["run"] = None
            recipients = recipients_from_probe(stdout) if proc.returncode == 0 else None
            if recipients is None:
                reason = error_text(stderr) if proc.returncode else "Missing or invalid hosted service disclosure."
                idle(True, "Could not verify recipients. " + (reason or "The connection check failed."))
                return
            if local_backend():
                if recipients != []:
                    idle(True, "Local mode refused a hosted service. No screen was shared.")
                    return
                begin_request(text, private)
                return
            path = consent_path()
            accepted = accepted_recipients(path)
            if not needs_consent(recipients, accepted):
                begin_request(text, private)
                return
            pending_consent = (text, private, recipients)
            idle(False, "Review the recipients before sharing.")
            consent_label.set_label(consent_question(recipients, accepted, private))
            consent_box.set_visible(True)
            consent_cancel.grab_focus()

        def wait_probe(proc, text, private):
            try:
                stdout, stderr = proc.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                stdout, stderr = proc.communicate()
                stderr = stderr + "\nThe connection check timed out."
            GLib.idle_add(probe_done, proc, stdout, stderr, text, private)

        def on_accept(*_):
            nonlocal pending_consent
            if pending_consent is None:
                return
            text, private, recipients = pending_consent
            pending_consent = None
            try:
                remember_consent(recipients, consent_path())
            except OSError as exc:
                idle(True, f"Could not save consent. {exc}")
                return
            begin_request(text, private)

        def on_cancel(*_):
            nonlocal pending_consent
            pending_consent = None
            idle(True, "Cancelled. No screen was shared.")

        def on_ask(*_):
            text = entry.get_text().strip()
            if not text or not ask.get_sensitive():
                return
            private = target.get_text().strip() if background.get_active() else ""
            if background.get_active() and not private:
                status.set_label("Choose an app, open Calculator, or enter the app name or PID below.")
                target.grab_focus()
                return
            idle(False, "Checking who receives this request…")
            stop.set_sensitive(True)
            spinner.start()
            try:
                proc = subprocess.Popen(
                    client_argv(client, brain.port), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, env=brain.client_env(),
                )
            except OSError as exc:
                idle(True, f"Could not verify recipients. {exc}")
                return
            state["run"] = proc
            threading.Thread(target=wait_probe, args=(proc, text, private), daemon=True).start()

        finishing_dictation = False
        dictation_selection = ()
        dictation_caret = 0
        held_keycode = None
        held_recording = False

        def restore_dictation_selection():
            if dictation_selection:
                entry.select_region(*dictation_selection)
            else:
                entry.set_position(dictation_caret)

        def dictation_done(proc, stdout, stderr):
            nonlocal held_recording
            if state["dictate"] is not proc:
                return
            state["dictate"] = None
            held_recording = False
            text = stdout.strip()
            if proc.returncode == 0 and text:
                updated, start, end = apply_dictation(entry.get_text(), text, dictation_selection)
                entry.set_text(updated)
                idle(True, "Review your transcript. Dictate again to replace the selection, press End to add more, or Ask to send.")
                entry.select_region(start, end)
            else:
                errors = "\n".join(line for line in stderr.splitlines() if dictation_status(line) is None)
                idle(True, error_text(errors) or "No speech was recognized. Try again.")
                restore_dictation_selection()

        def show_dictation_status(proc, line):
            nonlocal finishing_dictation
            message = dictation_status(line, held=held_recording)
            if state["dictate"] is not proc or message is None:
                return
            transcribing = line.strip() == "mic:transcribing"
            if transcribing:
                finishing_dictation = True
                dictate.set_sensitive(False)
                dictate.set_label("Transcribing…")
            if transcribing or not finishing_dictation:
                status.set_label(message)

        def wait_dictation(proc):
            def on_stderr(line, _received_at):
                if dictation_status(line) is not None:
                    GLib.idle_add(show_dictation_status, proc, line)

            stdout, stderr = client_output(proc, on_stderr)
            GLib.idle_add(dictation_done, proc, stdout, stderr)

        def finish_dictation():
            proc = state["dictate"]
            if proc is None or finishing_dictation:
                return
            try:
                proc.stdin.write("\n")
                proc.stdin.flush()
            except (BrokenPipeError, ValueError):
                pass
            show_dictation_status(proc, "mic:transcribing")

        def start_dictation(held=False):
            nonlocal finishing_dictation, dictation_selection, dictation_caret, held_recording
            if state["dictate"] or not ask.get_sensitive():
                return False
            dictation_selection = entry.get_selection_bounds()
            dictation_caret = entry.get_position()
            try:
                proc = subprocess.Popen(
                    dictate_argv(py, selected_mic) if selected_mic else dictate_argv(py),
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, text=True, env=child_env(),
                )
            except OSError as exc:
                idle(True, f"Could not start dictation. {exc}")
                restore_dictation_selection()
                return False
            state["dictate"] = proc
            finishing_dictation = False
            held_recording = held
            dictate.grab_focus()
            entry.set_sensitive(False)
            ask.set_sensitive(False)
            background.set_sensitive(False)
            target.set_sensitive(False)
            mic_button.set_sensitive(False)
            choose_app.set_sensitive(False)
            open_calculator.set_sensitive(False)
            stop.set_sensitive(True)
            dictate.set_label("Finish dictation")
            status.set_label("Starting microphone… Wait for Listening before speaking.")
            spinner.start()
            threading.Thread(target=wait_dictation, args=(proc,), daemon=True).start()
            return True

        def on_dictate(*_):
            if state["dictate"]:
                finish_dictation()
            else:
                start_dictation()

        def on_stop(*_):
            nonlocal pending_consent, held_recording
            pending_consent = None
            held_recording = False
            proc, state["run"] = state["run"], None
            if proc and proc.poll() is None:
                proc.terminate()
            mic, state["dictate"] = state["dictate"], None
            if mic and mic.poll() is None:
                mic.terminate()  # The helper handles SIGTERM and reaps its recorder.
            idle(True, "Stopped.")
            if mic:
                restore_dictation_selection()

        def key_pressed(_controller, keyval, keycode, modifiers):
            nonlocal held_keycode
            if keyval == Gdk.KEY_Escape and held_recording:
                on_stop()
                return True
            if keycode == held_keycode:
                return True
            control_only = modifiers & Gtk.accelerator_get_default_mod_mask() == Gdk.ModifierType.CONTROL_MASK
            if keyval != Gdk.KEY_space or not control_only:
                return False
            # Record only a fresh press in the active window. A held key must
            # be released before a second attempt, even after Stop or Escape.
            held_keycode = keycode
            if not win.is_active() or not ask.get_sensitive() or mic_popover.get_mapped() or app_popover.get_mapped():
                return True
            start_dictation(held=True)
            return True

        def key_released(_controller, _keyval, keycode, _modifiers):
            nonlocal held_keycode
            if keycode != held_keycode:
                return
            held_keycode = None
            if held_recording:
                finish_dictation()

        def focus_changed(*_):
            nonlocal held_keycode
            if win.is_active():
                return
            held_keycode = None
            if held_recording and not finishing_dictation:
                on_stop()

        def on_mode(*_):
            private = background.get_active()
            mode.set_label("Background" if private else "Dry run")
            target.set_visible(private)
            app_row.set_visible(private)
            warning.set_visible(private)
            note.set_label(provider_note(private))

        consent_accept.connect("clicked", on_accept)
        consent_cancel.connect("clicked", on_cancel)
        dictate.connect("clicked", on_dictate)
        keyboard = Gtk.EventControllerKey.new()
        keyboard.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keyboard.connect("key-pressed", key_pressed)
        keyboard.connect("key-released", key_released)
        win.add_controller(keyboard)
        win.connect("notify::is-active", focus_changed)
        mic_popover.connect("show", refresh_microphones)
        app_popover.connect("show", refresh_apps)
        target.connect("changed", manual_target_changed)
        open_calculator.connect("clicked", launch_calculator)
        background.connect("toggled", on_mode)
        entry.connect("activate", on_ask)
        ask.connect("clicked", on_ask)
        stop.connect("clicked", on_stop)
        spinner.start()
        threading.Thread(target=startup, daemon=True).start()
        refresh_microphones()
        win.present()

    app.connect("activate", activate)
    try:
        return app.run([sys.argv[0]])
    finally:
        on_quit = state["run"]
        if on_quit and on_quit.poll() is None:
            on_quit.terminate()
        mic, state["dictate"] = state["dictate"], None
        if mic and mic.poll() is None:
            mic.terminate()
            try:
                mic.wait(timeout=3)
            except subprocess.TimeoutExpired:
                mic.kill()
                mic.wait()
        brain.stop()


if __name__ == "__main__":
    sys.exit(main())
