"""Synthetic transport handshake tests. These fixtures use no compositor."""

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

import test_voice_dictation as dictation_fixtures

dictation = dictation_fixtures.dictation


MODULE_FILE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice" / "text_input.py"


@pytest.fixture
def text_input(monkeypatch):
    spec = importlib.util.spec_from_file_location("text_input", MODULE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "synthetic")
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-42")
    return module


def fake_native(module, tmp_path, *, bad_ready=False, exit_code=0):
    native = tmp_path / "freefall-text"
    marker = tmp_path / "attempted"
    response = b"bad-ready\n" if bad_ready else module.READY
    native.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "length = int.from_bytes(sys.stdin.buffer.read(2), 'big')\n"
        "literal = sys.stdin.buffer.read(length)\n"
        "assert len(sys.argv) == 1\n"
        f"sys.stdout.buffer.write({response!r})\n"
        "sys.stdout.flush()\n"
        "if sys.stdin.buffer.read(3) == b'go\\n':\n"
        f"    Path({str(marker)!r}).write_bytes(literal)\n"
        f"sys.exit({exit_code})\n"
    )
    native.chmod(0o700)
    module.TRANSPORT = native
    return marker


def test_ready_revalidates_once_and_preserves_literal(text_input, tmp_path):
    marker = fake_native(text_input, tmp_path)
    calls = []

    def revalidate():
        assert not marker.exists()
        calls.append(True)
        return True

    literal = "Type café 世界!"
    assert text_input.send(literal, revalidate) is True
    assert calls == [True]
    assert marker.read_text() == literal


def test_denied_final_checks_never_send_permission(text_input, tmp_path):
    marker = fake_native(text_input, tmp_path)
    with pytest.raises(text_input.Unavailable):
        text_input.send("sample", lambda: False)
    assert not marker.exists()


def test_invalid_handshake_never_calls_ready(text_input, tmp_path):
    marker = fake_native(text_input, tmp_path, bad_ready=True)
    with pytest.raises(text_input.Unavailable):
        text_input.send("sample", lambda: pytest.fail("Invalid helper called ready"))
    assert not marker.exists()


def test_failure_after_authorization_is_uncertain(text_input, tmp_path):
    marker = fake_native(text_input, tmp_path, exit_code=3)
    assert text_input.send("sample", lambda: True) is False
    assert marker.read_text() == "sample"


def test_accepts_full_character_limit_at_four_bytes_each(text_input, tmp_path):
    marker = fake_native(text_input, tmp_path)
    literal = "\U0001f642" * 512
    assert text_input.send(literal, lambda: True) is True
    assert marker.read_text() == literal


@pytest.mark.parametrize("literal", ["", "hello\t", "hello\n", "\x00", "\u202e", "\u2028", "x" * 513])
def test_forbidden_input_does_not_invoke_helper(text_input, tmp_path, literal):
    marker = fake_native(text_input, tmp_path)
    with pytest.raises(text_input.Unavailable):
        text_input.send(literal, lambda: pytest.fail("Invalid input called ready"))
    assert not marker.exists()


class Unavailable(Exception):
    pass


@pytest.fixture()
def native(monkeypatch, text_input):
    _, _, field = dictation_fixtures.scene(monkeypatch)
    snapshot = (123, "0x123", "browser", "Page", 1, (0, 0, 100, 100), 0)
    state = SimpleNamespace(
        window=(snapshot, 12345, "test-output"),
        locked=False,
        enabled=True,
        before=lambda: None,
        tries=[],
    )

    def no_editable_text():
        raise NotImplementedError()

    field.queryEditableText = no_editable_text

    def send(literal, ready):
        state.before()
        if not ready():
            raise Unavailable()
        state.tries.append(literal)
        field.insertText(field.caretOffset, literal, len(literal.encode("utf-8")))
        field.caretOffset += len(field.written)
        return True

    helper = SimpleNamespace(MAX_TEXT=text_input.MAX_TEXT, Unavailable=Unavailable, send=send)
    monkeypatch.setitem(sys.modules, "text_input", helper)
    monkeypatch.setitem(sys.modules, "preferences", SimpleNamespace(load=lambda: {"reviewed_gestures": state.enabled}))
    monkeypatch.setitem(
        sys.modules,
        "freefall_voice",
        SimpleNamespace(
            SessionLockCheck=lambda: lambda immediate=False: state.locked,
            voice_screen_requested=lambda: True,
        ),
    )
    monkeypatch.setattr(dictation, "_window", lambda _pid, _lock: None if state.locked else state.window)
    return state, field, helper


def test_only_guarded_path_can_use_native_and_readback_is_limited(native):
    state, field, _ = native
    assert dictation.insert("type café") == dictation.UNAVAILABLE
    assert not state.tries
    assert dictation.insert_guarded("type café") == "Text inserted."
    assert state.tries == ["café"]
    assert field.reads == [(7, 11)]
    assert field.caretOffset == 11


def test_native_requires_existing_preference(native):
    state, _, _ = native
    state.enabled = False
    assert dictation.reason(dictation.insert_guarded("type test")) == "unsupported"
    assert not state.tries


@pytest.mark.parametrize(
    "attrs",
    (
        {"id": "otpField"},
        {"html-input-name": "account-recovery-code"},
        {"autocomplete": "cc-number"},
        {"class": "xterm-helper-textarea"},
    ),
)
def test_protected_field_is_rejected_before_input(native, attrs):
    state, field, _ = native
    field.attrs = attrs
    assert dictation.reason(dictation.insert_guarded("type test")) == "protected"
    assert not state.tries and not field.reads


@pytest.mark.parametrize("change", ("selection", "caret", "lock", "window", "field", "monitor", "title"))
def test_revalidate_just_before_input(native, change):
    state, field, _ = native

    def takeover():
        if change == "selection":
            field.selections = 1
        elif change == "caret":
            field.caretOffset += 1
        elif change == "lock":
            state.locked = True
        elif change == "window":
            snapshot, started, monitor = state.window
            state.window = ((*snapshot[:1], "0x456", *snapshot[2:]), started, monitor)
        elif change == "monitor":
            snapshot, started, _ = state.window
            state.window = (snapshot, started, "other-output")
        elif change == "title":
            snapshot, started, monitor = state.window
            state.window = ((*snapshot[:3], "Another page", *snapshot[4:]), started, monitor)
        else:
            field.states.remove("STATE_FOCUSED")

    state.before = takeover
    assert dictation.reason(dictation.insert_guarded("type test")) == "changed"
    assert not state.tries and not field.reads


def test_accepts_an_ordinary_title_update_only_after_input(native):
    state, field, helper = native
    send = helper.send

    def dirty_title(text, ready):
        sent = send(text, ready)
        snapshot, started, monitor = state.window
        state.window = ((*snapshot[:3], "Page (modified)", *snapshot[4:]), started, monitor)
        return sent

    helper.send = dirty_title
    assert dictation.insert_guarded("type test") == "Text inserted."
    assert state.tries == ["test"]
    assert field.reads == [(7, 11)]


def test_process_replacement_after_input_prevents_readback(native):
    state, field, helper = native
    send = helper.send

    def replaced_process(text, ready):
        sent = send(text, ready)
        snapshot, started, monitor = state.window
        state.window = (snapshot, started + 1, monitor)
        return sent

    helper.send = replaced_process
    assert dictation.insert_guarded("type test") == dictation.UNVERIFIED
    assert state.tries == ["test"]
    assert not field.reads


@pytest.fixture
def blank_monaco(native, monkeypatch):
    state, field, helper = native
    snapshot, started, monitor = state.window
    state.window = ((*snapshot[:2], "com.microsoft.VSCode", *snapshot[3:]), started, monitor)
    field.attrs = {"class": "native-edit-context", "roledescription": "editor"}
    field.characterCount = 1
    field.caretOffset = 0
    state.text = "\n"
    monkeypatch.setattr(dictation, "NATIVE_VERIFY_SECONDS", 0.01)

    def read(start, end):
        field.reads.append((start, end))
        return state.text[start:end]

    def commit(literal, ready):
        state.before()
        if not ready():
            raise Unavailable()
        state.tries.append(literal)
        state.text = literal
        field.characterCount = len(literal)
        field.caretOffset = len(literal)
        return True

    field.getText = read
    helper.send = commit
    return state, field, helper


def test_native_monaco_verifies_literal_after_blank_placeholder_disappears(blank_monaco):
    state, field, _ = blank_monaco
    literal = "Café, 世界!"
    assert dictation.insert_guarded("type " + literal) == "Text inserted."
    assert state.tries == [literal]
    assert field.reads == [(0, 1), (0, 1), (0, len(literal))]


@pytest.mark.parametrize("change", ["content", "class", "role_description"])
def test_native_monaco_checks_placeholder_again_at_commit(blank_monaco, change):
    state, field, _ = blank_monaco

    def changed():
        if change == "content":
            state.text = "x"
        elif change == "class":
            field.attrs["class"] = "other"
        else:
            field.attrs["roledescription"] = "input"

    state.before = changed
    assert dictation.insert_guarded("type test") == dictation.CONTENTS_CHANGED
    assert not state.tries


@pytest.mark.parametrize("mismatch", ["app", "role", "text", "caret", "selection", "focus"])
def test_native_monaco_does_not_verify_unrelated_or_inconsistent_commit(blank_monaco, mismatch):
    state, field, helper = blank_monaco
    if mismatch == "app":
        snapshot, started, monitor = state.window
        state.window = ((*snapshot[:2], "browser", *snapshot[3:]), started, monitor)
    elif mismatch == "role":
        field.role = "ROLE_TEXT"
    commit = helper.send

    def commit_with_change(literal, ready):
        result = commit(literal, ready)
        if mismatch == "text":
            state.text = "TEXT"
        elif mismatch == "caret":
            field.caretOffset = 0
        elif mismatch == "selection":
            field.selections = 1
        elif mismatch == "focus":
            field.states.remove("STATE_FOCUSED")
        return result

    helper.send = commit_with_change
    assert dictation.insert_guarded("type test") == dictation.UNVERIFIED
    assert state.tries == ["test"]
    if mismatch in {"app", "role"}:
        assert not field.reads


def test_no_retry_after_uncertain_receipt(native):
    state, field, helper = native
    send = helper.send

    def uncertain_receipt(text, ready):
        send(text, ready)
        return False

    helper.send = uncertain_receipt
    assert dictation.insert_guarded("type test") == dictation.UNVERIFIED
    assert state.tries == ["test"]
    assert not field.reads


def test_no_retry_after_atspi_error(native):
    state, field, _ = native
    field.queryEditableText = lambda: field

    def fail(*_):
        raise TimeoutError

    field.insertText = fail
    assert dictation.insert_guarded("type test") == dictation.UNVERIFIED
    assert not state.tries
