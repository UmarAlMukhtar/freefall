"""The Linux prompt window's pure helpers (clients/linux/packaging/prompt.py).
The GTK part needs a desktop; these run anywhere."""

import importlib.util
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients" / "linux" / "packaging" / "prompt.py"
_spec = importlib.util.spec_from_file_location("linux_prompt", SCRIPT)
assert _spec and _spec.loader
prompt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prompt)


def test_free_port_is_bindable():
    port = prompt.free_port()
    with socket.socket() as s:
        s.bind(("127.0.0.1", port))


def test_client_output_reports_shortcut_prompt_before_exit():
    notice = (
        "Your desktop did not say which keys stop Freefall. Press your stop shortcut once now to confirm it "
        "(waiting 30 s). On Hyprland, bind keys to the global shortcut ai.freefall.app:freefall-stop."
    )
    script = "import sys; print(sys.argv[1], file=sys.stderr, flush=True); print(sys.stdin.readline().strip())"
    with subprocess.Popen(
        [sys.executable, "-c", script, notice], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    ) as proc:
        def on_stderr(line, received_at):
            match = prompt.STOP_PROMPT.fullmatch(line)
            try:
                assert match and match[1] == "30"
                assert received_at > 0
                assert proc.poll() is None
            finally:
                proc.stdin.write("session ready\n")
                proc.stdin.close()

        assert prompt.client_output(proc, on_stderr) == ("session ready\n", notice + "\n")
        assert proc.returncode == 0


def test_brain_uses_loopback_and_codex():
    argv = prompt.brain_argv("/app/python3", 5000)
    assert argv[:2] == ["/app/python3", "-I"]
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    assert argv[argv.index("--port") + 1] == "5000"
    assert argv[argv.index("--provider") + 1] == "chatgpt:gpt-6-luna"


def test_client_is_dry_run_full_screen():
    argv = prompt.client_argv("/app/freefall-linux", 5000, "What text is on this screen?")
    assert argv[argv.index("--brain") + 1] == "ws://127.0.0.1:5000/v1/session"
    assert argv[argv.index("--text") + 1] == "What text is on this screen?"
    assert "--mode" not in argv and "--private" not in argv  # the client defaults: dry-run, full screen


@pytest.mark.parametrize(
    ("state", "ok"),
    [("chatgpt\n", True), ("api-key", True), ("unknown", True), ("signed-out\n", False), ("missing", False)],
)
def test_login_problem(state, ok):
    assert (prompt.login_problem(state) is None) is ok


def test_answer_text_keeps_only_replies():
    out = "session s1 with brain\nc1 ok=true \nsay: The title is Hello.\nsay: Second line.\n"
    assert prompt.answer_text(out) == "The title is Hello.\nSecond line."
    assert prompt.answer_text("session s1 with brain\n") == ""


def test_answer_text_keeps_a_reply_with_line_breaks():
    out = "session s1 with brain\nsay: Two items:\n- one\n- two\nstopped: Esc pressed twice\nreleased: shift\n"
    assert prompt.answer_text(out) == "Two items:\n- one\n- two"


def test_stop_shortcut_counts_as_stopped():
    out = "session s1 with brain\nsay: Half an answer\nstopped: Esc pressed twice\n"
    assert prompt.stopped_by_user(out)
    assert prompt.answer_text(out) == "Half an answer"
    assert not prompt.stopped_by_user("session s1 with brain\nsay: stopped: is just text here\n")


def test_error_text():
    assert prompt.error_text("Freefall is sharing...\nerror: screen permission denied\n") == "screen permission denied"
    assert prompt.error_text("unknown argument --x\n") == "unknown argument --x"
    assert prompt.error_text("") == ""


def test_brain_error_takes_the_last_reason():
    lines = [
        "brain listening on ws://127.0.0.1:5000/v1/session",
        "task 1 error: Model call failed (chatgpt:x): Codex error: not signed in",
        "task 2 done",
    ]
    assert prompt.brain_error(lines) == "Model call failed (chatgpt:x): Codex error: not signed in"
    assert prompt.brain_error(["brain listening on ws://x"]) == ""
    assert prompt.brain_error(["task 3 timeout: Task exceeded its time limit"]) == "Task exceeded its time limit"
    assert prompt.brain_error(["task 4 max_turns: Too many steps"]) == "Too many steps"
    assert len(prompt.brain_error(["error: " + "x" * 900])) == 300


def test_stop_removes_the_control_socket(tmp_path, monkeypatch):
    monkeypatch.setattr(prompt.Path, "home", lambda: tmp_path)  # Windows reads USERPROFILE, not HOME
    sock = tmp_path / ".freefall" / "control-5000.sock"
    sock.parent.mkdir()
    sock.touch()
    brain = prompt.Brain(sys.executable)
    brain.port = 5000
    brain.proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    brain.stop()
    assert brain.proc.poll() is not None
    assert not sock.exists()


def test_demo_brain_uses_offline_provider_and_decider():
    argv = prompt.brain_argv("/app/python3", 5000, demo=True)
    assert argv[argv.index("--provider") + 1] == "fake:demo"
    assert argv[argv.index("--decider") + 1] == "local"


def test_background_client_uses_explicit_private_app():
    argv = prompt.client_argv("/app/freefall-linux", 5000, "Search", private="pid:1234")
    assert argv[-4:] == ["--mode", "background", "--private", "pid:1234"]


def test_dictate_uses_isolated_python():
    argv = prompt.dictate_argv("/app/python3")
    assert argv[:2] == ["/app/python3", "-I"]
    assert Path(argv[2]) == SCRIPT.with_name("dictate.py").resolve()


def test_dictation_status_distinguishes_recording_and_transcription():
    assert "listening" in prompt.dictation_status("mic:ready").lower()
    quiet = prompt.dictation_status("mic:quiet")
    signal = prompt.dictation_status("mic:signal")
    assert quiet and signal and quiet != signal
    assert "transcribing" in prompt.dictation_status("mic:transcribing").lower()
    assert prompt.dictation_status("No speech was recognized.") is None
    assert prompt.dictation_status("mic:unknown") is None


def test_command_failure_comes_from_client_results():
    first = "c_000000000001"
    second = "c_000000000002"
    assert prompt.command_failure(f"session s1\n{first} ok=false safety_refused\nsay: Partial result") == (
        "Freefall’s safety checks blocked the command."
    )
    assert prompt.command_failure(f"session s1\n{first} ok=true\nsay: Example\n{second} ok=false stale_target") == ""
    assert prompt.command_failure(f"session s1\n{first} ok=false stale_target\n{second} ok=true") == ""
    assert prompt.command_failure(f"session s1\n{first} ok=true\nlog: details\n{second} ok=false stale_target") == ""
    assert prompt.command_failure(f"{first} ok=false stale_target\n{second} ok=false private content") == (
        "The client refused the command."
    )
    assert prompt.command_failure(
        f"{first} ok=true\n{second} ok=false bad_command: background mode on Linux acts on elements only "
        "(press #N, type #N, focus #N); pointer and keys need drive mode"
    ) == "Background mode can only use accessible controls in the selected app. Try asking for its named buttons."


def test_command_summary_reports_mode_and_command_count():
    stdout = "session s_123\nc1 ok=true \nlog: some detail"
    assert prompt.command_summary(stdout, False) == (
        "Dry run complete. Freefall previewed 1 command. Nothing on your screen changed."
    )
    assert prompt.command_summary(stdout, True) == "Freefall completed 1 command in Background mode."
    assert prompt.command_summary("session s_123", False) == "Freefall returned no answer or commands."


def test_connection_check_contains_no_question_or_target():
    argv = prompt.client_argv("/app/freefall-linux", 5000)
    assert argv == ["/app/freefall-linux", "--brain", "ws://127.0.0.1:5000/v1/session"]
    assert "--yes" not in prompt.client_argv("/app/freefall-linux", 5000, "Question", "calc")
    assert "--only-named-hosted" in prompt.brain_argv("/app/python3", 5000)


def test_brain_client_credentials_are_bound_to_its_loopback_address(monkeypatch):
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "unrelated")
    monkeypatch.setenv("FREEFALL_OWNER_BRAIN", "ws://another-host:8765/v1/session")
    assert "FREEFALL_OWNER_TOKEN" not in prompt.child_env()
    assert "FREEFALL_OWNER_BRAIN" not in prompt.child_env()
    brain = prompt.Brain(sys.executable)
    brain.port = 5000
    brain.token = "local-token"
    assert brain.client_env()["FREEFALL_OWNER_TOKEN"] == "local-token"
    assert brain.client_env()["FREEFALL_OWNER_BRAIN"] == "ws://127.0.0.1:5000/v1/session"


def verified_probe(line):
    return f"session s1 with brain\n{prompt.BRAIN_VERIFIED}\n{line}\n{prompt.NO_SCREEN_SENT}\n"


def test_metadata_only_probe_names_exact_recipients():
    names = "OpenRouter (Google model) (planner); OpenAI (safety check, speech-to-text)"
    assert prompt.recipients_from_probe(verified_probe(prompt.HOSTED_TO + names)) == [
        "OpenRouter (Google model)", "OpenAI",
    ]
    assert prompt.recipients_from_probe(verified_probe(prompt.HOSTED_NONE)) == []
    assert prompt.recipients_from_probe(verified_probe(prompt.HOSTED_TO + "an unknown service (planner)")) == [
        "an unknown service",
    ]


@pytest.mark.parametrize("value", [
    "",
    prompt.HOSTED_NONE,
    verified_probe(prompt.HOSTED_TO + "OpenAI"),
    verified_probe(prompt.HOSTED_TO + "OpenAI (invalid role)"),
    verified_probe(prompt.HOSTED_TO + " (planner)"),
    verified_probe(prompt.HOSTED_NONE + "\n" + prompt.HOSTED_TO + "OpenAI (planner)"),
    verified_probe(prompt.HOSTED_TO + "OpenAI (planner)").replace(prompt.BRAIN_VERIFIED, "brain not verified"),
    verified_probe(prompt.HOSTED_TO + "OpenAI (planner)").replace(prompt.NO_SCREEN_SENT, ""),
])
def test_invalid_probe_fails_closed(value):
    assert prompt.recipients_from_probe(value) is None


def test_consent_requires_first_approval_even_if_all_jobs_are_local(tmp_path):
    path = tmp_path / ".freefall" / "client-consent.json"
    assert prompt.needs_consent([], prompt.accepted_recipients(path))
    assert not path.exists()
    prompt.remember_consent([], path)
    assert prompt.accepted_recipients(path) == set()
    assert not prompt.needs_consent([], prompt.accepted_recipients(path))
    assert prompt.needs_consent(["OpenAI"], prompt.accepted_recipients(path))


def test_review_and_cancellation_do_not_save_consent(tmp_path):
    path = tmp_path / ".freefall" / "client-consent.json"
    prompt.remember_consent(["Anthropic"], path)
    before = path.read_bytes()
    recipients = ["Anthropic", "OpenAI"]
    accepted = prompt.accepted_recipients(path)
    assert prompt.needs_consent(recipients, accepted)
    message = prompt.consent_question(recipients, accepted, "calculator")
    assert "selected app’s screenshot and accessible text" in message
    assert "Anthropic, OpenAI" in message
    assert "New recipients since your last approval: OpenAI." in message
    # Calculating the disclosure never saves consent. Only the explicit accept path writes.
    assert path.read_bytes() == before
    assert prompt.needs_consent(recipients, prompt.accepted_recipients(path))


def test_accept_remembers_exact_names_and_keeps_existing_approval(tmp_path):
    path = tmp_path / ".freefall" / "client-consent.json"
    prompt.remember_consent(["Anthropic"], path)
    prompt.remember_consent(["OpenRouter (Google model)", "OpenAI"], path)
    approved = prompt.accepted_recipients(path)
    assert approved == {"Anthropic", "OpenRouter (Google model)", "OpenAI"}
    assert not prompt.needs_consent(["OpenAI"], approved)
    assert prompt.needs_consent(["OpenRouter"], approved)


def test_consent_file_error_never_replaces_existing_record(tmp_path, monkeypatch):
    path = tmp_path / "client-consent.json"
    prompt.remember_consent(["OpenAI"], path)
    before = path.read_bytes()

    def reject_replace(source, target):
        raise OSError("read-only filesystem")

    monkeypatch.setattr(prompt.os, "replace", reject_replace)
    with pytest.raises(OSError, match="read-only filesystem"):
        prompt.remember_consent(["Anthropic"], path)
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("bad_json", ["", "{", "[]", '{"accepted": [42]}'])
def test_invalid_consent_file_is_no_approval(tmp_path, bad_json):
    path = tmp_path / "client-consent.json"
    path.write_text(bad_json, encoding="utf-8")
    accepted = prompt.accepted_recipients(path)
    assert accepted is None
    assert prompt.needs_consent([], accepted)
    assert prompt.needs_consent(["OpenAI"], accepted)


def test_retry_replaces_selected_fragment():
    previous = "and add 2 plus 3"
    command = "Open calculator and add 2 plus 3."
    assert prompt.apply_dictation(previous, command, (0, len(previous))) == (
        command, 0, len(command)
    )


def test_retry_uses_the_new_transcript_selection():
    prefix = "Please "
    first = "open calculator"
    second = "Open calculator and add 2 plus 3."
    existing, start, end = prompt.apply_dictation(prefix, first, ())
    assert (existing, start, end) == (prefix + first, len(prefix), len(prefix + first))
    assert prompt.apply_dictation(existing, first, (start, end)) == (
        existing, start, end
    )
    assert prompt.apply_dictation(existing, second, (start, end)) == (
        prefix + second, len(prefix), len(prefix + second)
    )


@pytest.mark.parametrize(
    ("existing", "transcript", "expected"),
    [
        ("", "Open the calculator.", "Open the calculator."),
        ("Open the calculator.", "Add two plus three.", "Open the calculator. Add two plus three."),
        ("Please  ", "open the calculator", "Please  open the calculator"),
        ("Please\t", "open the calculator", "Please\topen the calculator"),
        ("  Please", "open the calculator", "  Please open the calculator"),
    ],
)
def test_dictation_continuation_appends_when_nothing_is_selected(existing, transcript, expected):
    start = len(expected) - len(transcript)
    assert prompt.apply_dictation(existing, transcript, ()) == (expected, start, len(expected))


def test_dictation_replaces_only_selected_characters():
    prefix = "  Please "
    selected = "open calendar"
    suffix = " next.  "
    transcript = "open calculator"
    existing = prefix + selected + suffix
    expected = prefix + transcript + suffix
    assert prompt.apply_dictation(
        existing, transcript, (len(prefix), len(prefix + selected))
    ) == (expected, len(prefix), len(prefix + transcript))


def test_dictation_keeps_unicode_character_offsets():
    prefix = "🙂 Café — "
    selected = "calendar"
    suffix = " next"
    transcript = "calculator"
    assert prompt.apply_dictation(
        prefix + selected + suffix, transcript, (len(prefix), len(prefix + selected))
    ) == (prefix + transcript + suffix, len(prefix), len(prefix + transcript))


def test_running_apps_only_lists_mapped_visible_other_processes():
    entries = [
        {"class": "org.gnome.Calculator", "title": "Private title", "pid": 123, "mapped": True, "hidden": False},
        {"class": "org.gnome.Calculator", "title": "Another private title", "pid": 123, "mapped": True, "hidden": False},
        {"class": "org.gnome.TextEditor", "title": "Secret document", "pid": 456, "mapped": True, "hidden": False},
        {"class": "Hidden", "pid": 501, "mapped": True, "hidden": True},
        {"class": "Unmapped", "pid": 502, "mapped": False, "hidden": False},
        {"class": "Freefall", "pid": 999, "mapped": True, "hidden": False},
        {"class": "Invalid", "pid": 0, "mapped": True, "hidden": False},
        {"class": "Invalid", "pid": -1, "mapped": True, "hidden": False},
        {"class": "Invalid", "pid": "503", "mapped": True, "hidden": False},
        {"class": "Invalid", "pid": True, "mapped": True, "hidden": False},
    ]
    apps = prompt.running_apps(json.dumps(entries), own_pid=999)
    assert len(apps) == 2
    assert {pid for _, pid in apps} == {123, 456}
    labels = {pid: label for label, pid in apps}
    assert "org.gnome.Calculator" in labels[123]
    assert "org.gnome.TextEditor" in labels[456]
    for label in labels.values():
        assert "Private title" not in label
        assert "Another private title" not in label
        assert "Secret document" not in label


@pytest.mark.parametrize("stdout", ["", "{", "null", '"unexpected"', '{"clients": []}', "[null]"])
def test_running_apps_handles_malformed_listing(stdout):
    assert prompt.running_apps(stdout, own_pid=999) == []


def test_parse_microphones_preserves_id_description_and_default():
    microphones = [
        {"name": "test_builtin_input", "description": "Built-in microphone", "default": False},
        {"name": "test_headset_input", "description": "Headset microphone", "default": True},
        {"name": "test_headset_input", "description": "Duplicate", "default": True},
        None,
    ]
    assert prompt.parse_microphones(json.dumps(microphones)) == [
        ("test_builtin_input", "Built-in microphone", False),
        ("test_headset_input", "Headset microphone", True),
    ]


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "{",
        "null",
        '"unexpected"',
        '{"microphones": []}',
        "[null]",
        '[{"name": 42, "description": "Microphone", "default": false}]',
        '[{"name": "input", "description": 42, "default": false}]',
        '[{"name": "input", "description": "Microphone", "default": "false"}]',
    ],
)
def test_parse_microphones_handles_malformed_listing(stdout):
    assert prompt.parse_microphones(stdout) == []


def test_dictate_argv_keeps_default_and_passes_selected_microphone_as_one_argument():
    default = prompt.dictate_argv("/app/python3")
    assert default == ["/app/python3", "-I", str(SCRIPT.with_name("dictate.py"))]
    assert prompt.dictate_argv("/app/python3", mic="") == default
    assert prompt.dictate_argv("/app/python3", mic="test target; literal") == [
        *default, "--mic", "test target; literal",
    ]
