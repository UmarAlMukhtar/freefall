"""The hosted ordinal fallback stays scoped to a focused YouTube browser."""

import importlib.util
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/hosted.py"
spec = importlib.util.spec_from_file_location("voice_youtube_hosted", SCRIPT)
hosted = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hosted)

REQUEST = (
    "In YouTube, click the first visible full-length video card in the main video "
    "grid counting row by row excluding ads or Shorts"
)


PLAYER_REQUEST = "In YouTube, click the Full screen button on the video player"
WATCH_ID = "AaBbCcDdE_1"


@pytest.mark.parametrize("ordinal", ["first", "second", "third"])
def test_exact_ordinal_fallback_route(ordinal):
    text = REQUEST.replace("first", ordinal)
    assert hosted.route(text) == ("action", "YouTube")
    assert hosted.YOUTUBE_ORDINAL_REQUEST.fullmatch(text)


@pytest.mark.parametrize(
    ("browser", "title", "allowed"),
    [
        ("brave-browser", "YouTube - Brave", True),
        ("brave", "Videos - YouTube - Brave Browser", True),
        ("org.mozilla.firefox", "Videos - YouTube — Mozilla Firefox", True),
        ("brave-browser", "YouTube - Wikipedia - Brave", False),
        ("brave-browser", "YouTube support - Brave", False),
        ("firefox", "YouTube - Brave", False),
        ("org.gnome.Calculator", "YouTube", False),
        ("org.fake.brave", "YouTube", False),
    ],
)
def test_ordinal_target_requires_compositor_browser_and_strict_title(monkeypatch, browser, title, allowed):
    pid = hosted.os.getpid()
    window = {"pid": pid, "class": browser, "initialClass": browser if allowed else "brave-browser", "title": title}
    monkeypatch.setattr(hosted.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(window)))
    if allowed:
        assert hosted.active_target("YouTube", youtube_ordinal=True) == f"pid:{pid}"
    else:
        with pytest.raises(hosted.RequestError):
            hosted.active_target("YouTube", youtube_ordinal=True)


def test_ordinal_fallback_rechecks_focused_browser_before_native_launch(monkeypatch):
    key = (42, "0xabc")

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {}

        def stop(self):
            pass

    calls = []

    def target(app, *, youtube_target=None):
        assert app == "YouTube"
        assert youtube_target == key
        calls.append(app)
        if len(calls) == 1:
            return "pid:42"
        raise hosted.RequestError("The focused YouTube window changed.")

    monkeypatch.setattr(hosted, "active_target", target)
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted, "remembered_screen_enabled", lambda: False)
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.prompt, "accepted_recipients", lambda path: {"OpenAI"})
    probe = "\n".join(
        [hosted.prompt.BRAIN_VERIFIED, hosted.prompt.HOSTED_TO + "OpenAI (planner)", hosted.prompt.NO_SCREEN_SENT]
    )
    monkeypatch.setattr(hosted.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=probe))
    monkeypatch.setattr(hosted.subprocess, "Popen", lambda *args, **kwargs: pytest.fail("Unexpected native launch"))
    with pytest.raises(hosted.RequestError, match="changed"):
        hosted.ask_screen(REQUEST, "pid:42", youtube_target=key)
    assert len(calls) == 2


def test_target_key_rejects_another_window_in_same_process(monkeypatch):
    pid = hosted.os.getpid()
    window = {"pid": pid, "class": "brave", "title": "YouTube", "address": "0xdef"}
    monkeypatch.setattr(hosted.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=json.dumps(window)))
    assert hosted.active_target("YouTube", youtube_target=(pid, "0xdef")) == f"pid:{pid}"
    with pytest.raises(hosted.RequestError, match="changed"):
        hosted.active_target("YouTube", youtube_target=(pid, "0xabc"))


@pytest.mark.parametrize(
    ("text", "key"),
    [
        (REQUEST, None),
        (REQUEST, [True, "0xabc"]),
        (REQUEST, [42, "bad"]),
        (REQUEST, [42, "0xabc", "extra"]),
        (REQUEST, {"pid": 42, "address": "0xabc"}),
        ("What is time?", [42, "0xabc"]),
        ("In Calculator, press two", [42, "0xabc"]),
        ("In YouTube, click play", [42, "0xabc"]),
    ],
)
def test_invalid_target_metadata_stops_before_hosted_call(monkeypatch, capsys, text, key):
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": text, "youtube_target": key})))
    monkeypatch.setattr(hosted, "active_target", lambda *args, **kwargs: pytest.fail("Unexpected target lookup"))
    monkeypatch.setattr(hosted, "ask_screen", lambda *args, **kwargs: pytest.fail("Unexpected hosted call"))
    assert hosted.main() == 1
    assert json.loads(capsys.readouterr().out)["event"] == "error"


def test_valid_key_is_verified_before_ask_screen(monkeypatch, capsys):
    key = [42, "0xabc"]
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": REQUEST, "youtube_target": key})))
    calls = []

    def target(app, *, youtube_target):
        calls.append((app, youtube_target))
        return "pid:42"

    def ask(text, private, *, youtube_target):
        calls.append((text, private, youtube_target))
        return "Done."

    monkeypatch.setattr(hosted, "active_target", target)
    monkeypatch.setattr(hosted, "ask_screen", ask)
    assert hosted.main() == 0
    assert calls == [("YouTube", tuple(key)), (REQUEST, "pid:42", tuple(key))]
    assert json.loads(capsys.readouterr().out)["event"] == "done"


def test_ordinal_protocol_requires_original_target(monkeypatch, capsys):
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps({"text": REQUEST})))
    monkeypatch.setattr(hosted, "ask_screen", lambda *args, **kwargs: pytest.fail("Unexpected hosted call"))
    assert hosted.main() == 1
    assert json.loads(capsys.readouterr().out)["event"] == "error"


@pytest.mark.parametrize("focus_result", ["origin_mismatch", "timeout", "match"])
@pytest.mark.parametrize(
    ("text", "view_state"),
    [
        (REQUEST, None),
        (PLAYER_REQUEST, ("fullscreen", "on")),
        (PLAYER_REQUEST.replace("Full screen", "Exit full screen"), ("fullscreen", "off")),
        (PLAYER_REQUEST.replace("Full screen", "Theater mode"), ("theater", "on")),
        (PLAYER_REQUEST.replace("Full screen", "Default view"), ("theater", "off")),
    ],
)
def test_rechecks_origin_after_probe_before_native_client(monkeypatch, focus_result, text, view_state):
    calls = []
    key = (42, "0xabc")

    class Brain:
        port = 12345

        def __init__(self, py):
            pass

        def start(self):
            return None

        def client_env(self):
            return {}

        def stop(self):
            calls.append("stop")

    class Native:
        returncode = 0

        def poll(self):
            return 0

    monkeypatch.setattr(hosted, "active_target", lambda *args, **kwargs: calls.append("active_target") or "pid:42")
    monkeypatch.setattr(hosted, "ensure_openai_consent", lambda: None)
    monkeypatch.setattr(hosted, "remembered_screen_enabled", lambda: False)
    monkeypatch.setattr(hosted.prompt, "Brain", Brain)
    monkeypatch.setattr(hosted.prompt, "accepted_recipients", lambda path: {"OpenAI"})
    probe = "\n".join(
        [hosted.prompt.BRAIN_VERIFIED, hosted.prompt.HOSTED_TO + "OpenAI (planner)", hosted.prompt.NO_SCREEN_SENT]
    )

    def run(argv, **kwargs):
        if argv[0] != "/usr/bin/python3":
            calls.append("probe")
            return SimpleNamespace(returncode=0, stdout=probe)
        assert argv == [
            "/usr/bin/python3",
            "-I",
            "-B",
            str(SCRIPT.with_name("youtube_view.py")),
            "--check-youtube-focus",
            "42",
            "0xabc",
            *([WATCH_ID, *view_state] if view_state is not None else []),
        ]
        assert kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == hosted.subprocess.DEVNULL
        assert kwargs["timeout"] <= 3
        calls.append("origin")
        if focus_result == "timeout":
            raise hosted.subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(returncode=0 if focus_result == "match" else 1)

    def launch(*args, **kwargs):
        calls.append("native")
        return Native()

    monkeypatch.setattr(hosted.subprocess, "run", run)
    monkeypatch.setattr(hosted.subprocess, "Popen", launch)
    monkeypatch.setattr(hosted.prompt, "client_output", lambda *args: ("say: Done.\n", ""))
    target_kwargs = {"youtube_target": key}
    if view_state is not None:
        target_kwargs["youtube_watch_id"] = WATCH_ID
    if focus_result == "match":
        assert hosted.ask_screen(text, "pid:42", **target_kwargs) == "Done."
        assert calls == ["active_target", "probe", "origin", "active_target", "native", "stop"]
    else:
        with pytest.raises(hosted.RequestError, match="verify"):
            hosted.ask_screen(text, "pid:42", **target_kwargs)
        assert calls == ["active_target", "probe", "origin", "stop"]


@pytest.mark.parametrize("button", ["Full screen", "Exit full screen", "Theater mode", "Default view"])
def test_exact_player_fallback_route(button):
    text = PLAYER_REQUEST.replace("Full screen", button)
    assert hosted.route(text) == ("action", "YouTube")
    assert hosted.YOUTUBE_PLAYER_REQUEST.fullmatch(text)


@pytest.mark.parametrize(
    "payload",
    [
        {"text": PLAYER_REQUEST},
        {"text": PLAYER_REQUEST, "youtube_target": [42, "0xabc"]},
        {"text": PLAYER_REQUEST, "youtube_target": [42, "0xabc"], "youtube_watch_id": None},
        {"text": PLAYER_REQUEST, "youtube_target": [42, "0xabc"], "youtube_watch_id": "x"},
        {"text": PLAYER_REQUEST, "youtube_target": [42, "0xabc"], "youtube_watch_id": "a" * 10 + "!"},
        {"text": PLAYER_REQUEST, "youtube_watch_id": WATCH_ID},
        {"text": REQUEST, "youtube_target": [42, "0xabc"], "youtube_watch_id": WATCH_ID},
        {"text": "In YouTube, click Play", "youtube_target": [42, "0xabc"], "youtube_watch_id": WATCH_ID},
    ],
)
def test_player_protocol_rejects_invalid_metadata(monkeypatch, capsys, payload):
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(hosted, "active_target", lambda *args, **kwargs: pytest.fail("Unexpected target lookup"))
    monkeypatch.setattr(hosted, "ask_screen", lambda *args, **kwargs: pytest.fail("Unexpected hosted call"))
    assert hosted.main() == 1
    assert json.loads(capsys.readouterr().out)["event"] == "error"


def test_player_protocol_preserves_watch_target(monkeypatch, capsys):
    key = [42, "0xabc"]
    payload = {"text": PLAYER_REQUEST, "youtube_target": key, "youtube_watch_id": WATCH_ID}
    monkeypatch.setattr(hosted.sys, "stdin", io.StringIO(json.dumps(payload)))
    calls = []

    def target(app, *, youtube_target):
        calls.append((app, youtube_target))
        return "pid:42"

    def ask(text, private, *, youtube_target, youtube_watch_id):
        calls.append((text, private, youtube_target, youtube_watch_id))
        return "Done."

    monkeypatch.setattr(hosted, "active_target", target)
    monkeypatch.setattr(hosted, "ask_screen", ask)
    assert hosted.main() == 0
    assert calls == [("YouTube", tuple(key)), (PLAYER_REQUEST, "pid:42", tuple(key), WATCH_ID)]
    assert json.loads(capsys.readouterr().out)["event"] == "done"


def test_player_focus_check_passes_watch_id_and_state(monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(hosted.subprocess, "run", run)
    with pytest.raises(hosted.RequestError, match="Could not verify"):
        hosted.verify_youtube_focus((42, "0xabc"), WATCH_ID, ("fullscreen", "on"))
    assert calls[0][-6:] == ["--check-youtube-focus", "42", "0xabc", WATCH_ID, "fullscreen", "on"]
