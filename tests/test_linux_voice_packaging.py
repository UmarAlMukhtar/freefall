"""Regression coverage for the Fedora voice deployment preflight and defaults."""

import os
import shutil
import signal
import stat
import subprocess
from pathlib import Path

import pytest


PACKAGING = Path(__file__).resolve().parents[1] / "clients/linux/packaging"
VOICE = PACKAGING / "voice"
MODULES = (
    "accent.py",
    "action.py",
    "app_goal.py",
    "calculator.py",
    "chat_history.py",
    "command_learning.py",
    "conversation.py",
    "desktop_turn.py",
    "dictation.py",
    "draft_request.py",
    "freefall_voice.py",
    "gesture_review.py",
    "gestures.py",
    "glyph_launcher.py",
    "glyph_pointer.py",
    "grounded.py",
    "hosted.py",
    "ink.py",
    "listener.py",
    "local_actions.py",
    "media.py",
    "memory_panel.py",
    "native_view.py",
    "overlay.py",
    "personal_memory.py",
    "playlists.py",
    "point.py",
    "preferences.py",
    "preview.py",
    "session_tasks.py",
    "speaker.py",
    "speaker_setup.py",
    "speech_names.py",
    "spotify.py",
    "text_input.py",
    "transcribe.py",
    "understand.py",
    "visual_target.py",
    "wait_for_session.py",
    "youtube.py",
    "youtube_channels.py",
    "youtube_lookup.py",
    "youtube_navigation.py",
    "youtube_view.py",
)


def write_executable(path, contents):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    path.chmod(0o755)


@pytest.mark.parametrize("opt_out", [None, "1", "true", "0"])
def test_launcher_preserves_restore_token_opt_out(tmp_path, opt_out):
    client = tmp_path / ".local/opt/freefall/bin/freefall-linux"
    write_executable(client, '#!/bin/sh\nprintf "%s" "${FREEFALL_NO_RESTORE_TOKEN-unset}"\n')
    env = dict(os.environ, HOME=str(tmp_path))
    env.pop("FREEFALL_NO_RESTORE_TOKEN", None)
    if opt_out is not None:
        env["FREEFALL_NO_RESTORE_TOKEN"] = opt_out
    result = subprocess.run(
        ["/bin/sh", str(PACKAGING / "freefall-fedora"), "--check"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == ("unset" if opt_out is None else opt_out)


@pytest.mark.parametrize("failure", [None, "speech_names", "command_learning", "accent"])
def test_forget_corrections_attempts_all_stores(tmp_path, failure):
    voice = tmp_path / ".local/opt/freefall/gui/voice"
    voice.mkdir(parents=True)
    for module in ("speech_names", "command_learning", "accent"):
        result = module != failure
        (voice / f"{module}.py").write_text(
            "from pathlib import Path\n"
            "def forget():\n"
            f"    Path(__file__).with_suffix('.cleared').touch()\n"
            f"    return {result!r}\n"
        )

    result = subprocess.run(
        ["/bin/sh", str(PACKAGING / "freefall-fedora"), "forget-corrections"],
        env=dict(os.environ, HOME=str(tmp_path)),
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if failure is None else 1)
    assert {marker.stem for marker in voice.glob("*.cleared")} == {
        "speech_names",
        "command_learning",
        "accent",
    }
    if failure is None:
        assert not result.stderr
    else:
        assert "Unable to clear" in result.stderr


def test_voice_service_uses_portal_restore_token_default():
    service = (VOICE / "freefall-voice.service").read_text()
    assert "FREEFALL_NO_RESTORE_TOKEN" not in service


def test_voice_module_inventory():
    assert {path.name for path in VOICE.glob("*.py")} == set(MODULES)


@pytest.mark.parametrize("missing", MODULES)
def test_installer_checks_every_voice_module_before_deployment(tmp_path, missing):
    runtime = tmp_path / "home/.local/opt/freefall"
    for name in ("bin/freefall-linux", "venv/bin/python", "wake/venv/bin/python"):
        write_executable(runtime / name, "#!/bin/sh\nexit 0\n")

    source = tmp_path / "source"
    source.mkdir()
    for name in MODULES:
        if name != missing:
            (source / name).write_text("# voice module\n")
    shutil.copyfile(VOICE / "install-voice.sh", source / "install-voice.sh")

    state = tmp_path / "state"
    result = subprocess.run(
        ["/usr/bin/bash", str(source / "install-voice.sh")],
        env=dict(os.environ, HOME=str(tmp_path / "home"), XDG_STATE_HOME=str(state)),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert result.stderr.strip() == f"Voice source missing: {missing}"
    assert not state.exists()


@pytest.mark.parametrize("supports_review", [True, False])
@pytest.mark.parametrize("build_condition", ["available", "missing-glib", "missing-compiler", "text-build-failure"])
def test_installer_stages_wayland_helper_without_starting_voice(tmp_path, supports_review, build_condition):
    home = tmp_path / "home"
    runtime = home / ".local/opt/freefall"
    usage = "freefall-linux --review-view" if supports_review else "freefall-linux --mode"
    write_executable(runtime / "bin/freefall-linux", f"#!/bin/sh\nprintf '%s\\n' '{usage}'\nexit 2\n")
    for name in ("venv/bin/python", "wake/venv/bin/python"):
        write_executable(runtime / name, "#!/bin/sh\nexit 0\n")
    wake_model = runtime / "wake/model"
    wake_model.mkdir()
    for name in ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt", "bpe.model", "keywords.txt"):
        (wake_model / name).write_text("fixture")
    source = tmp_path / "source/voice"
    source.mkdir(parents=True)
    for name in MODULES:
        (source / name).write_text("# voice module\n")
    for name in ("install-voice.sh", "ai.freefall.app.desktop", "freefall-voice.service", "FreefallGlyph.qml"):
        shutil.copyfile(VOICE / name, source / name)
    shutil.copyfile(PACKAGING / "freefall-fedora", source.parent / "freefall-fedora")
    write_executable(
        source / "wayland/build.sh",
        '#!/bin/sh\nprintf \'#!/bin/sh\\nexit 42\\n\' > "$1"\nchmod 755 "$1"\n',
    )
    pointer_xml = "wlr-virtual-pointer-unstable-v1.xml"
    text_xml = "input-method-unstable-v2.xml"
    for protocol in (pointer_xml, text_xml):
        shutil.copyfile(VOICE / "wayland" / protocol, source / "wayland" / protocol)
    write_executable(
        source / "wayland/build-text.sh",
        "#!/bin/sh\nexit 43\n"
        if build_condition == "text-build-failure"
        else '#!/bin/sh\nprintf \'#!/bin/sh\\nexit 44\\n\' > "$1"\nchmod 755 "$1"\n',
    )
    mock_bin = tmp_path / "bin"
    for name in ("cc", "wayland-scanner"):
        write_executable(mock_bin / name, "#!/bin/sh\nexit 0\n")
    write_executable(
        mock_bin / "pkg-config",
        "#!/bin/sh\n"
        'case "$*" in\n'
        '  "--exists wayland-client") exit 0 ;;\n'
        f'  "--exists wayland-client glib-2.0") exit {int(build_condition == "missing-glib")} ;;\n'
        "  *) exit 92 ;;\n"
        "esac\n",
    )
    write_executable(
        mock_bin / "systemctl",
        "#!/bin/sh\n"
        'printf "%s\\n" "$2" >> "$FREEFALL_TEST_CALLS"\n'
        'case "$2" in\n'
        "  is-active|is-enabled) exit 1 ;;\n"
        "  daemon-reload) exit 0 ;;\n"
        "  *) exit 92 ;;\n"
        "esac\n",
    )
    calls = tmp_path / "calls"
    result = subprocess.run(
        ["/usr/bin/bash", str(source / "install-voice.sh")],
        env=dict(
            os.environ,
            HOME=str(home),
            CC=str(mock_bin / "missing-compiler") if build_condition == "missing-compiler" else "cc",
            PATH=f"{mock_bin}:{os.environ['PATH']}",
            XDG_STATE_HOME=str(tmp_path / "state"),
            FREEFALL_TEST_CALLS=str(calls),
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if build_condition == "text-build-failure":
        assert result.returncode == 43
        assert not (runtime / "gui/voice").exists()
        assert calls.read_text().splitlines() == ["is-enabled", "is-active"]
        return
    assert result.returncode == 0, result.stderr
    installed = runtime / "gui/voice/freefall-gesture"
    protocol = installed.with_name("freefall-gesture-protocol.xml")
    if supports_review and build_condition != "missing-compiler":
        assert installed.read_text() == "#!/bin/sh\nexit 42\n"
        assert os.access(installed, os.X_OK)
        assert protocol.read_bytes() == (VOICE / "wayland" / pointer_xml).read_bytes()
    else:
        assert not installed.exists()
        assert not protocol.exists()
    text_helper = installed.with_name("freefall-text")
    text_protocol = installed.with_name("freefall-text-protocol.xml")
    if build_condition == "available":
        assert text_helper.read_text() == "#!/bin/sh\nexit 44\n"
        assert os.access(text_helper, os.X_OK)
        assert text_protocol.read_bytes() == (VOICE / "wayland" / text_xml).read_bytes()
    else:
        assert not text_helper.exists()
        assert not text_protocol.exists()
        assert "Wayland literal text helper skipped" in result.stderr
    assert (installed.parent / "text_input.py").read_text() == "# voice module\n"
    glyph_qml = installed.parent / "FreefallGlyph.qml"
    assert glyph_qml.read_bytes() == (VOICE / "FreefallGlyph.qml").read_bytes()
    assert stat.S_IMODE(glyph_qml.stat().st_mode) == 0o644
    assert calls.read_text().splitlines() == ["is-enabled", "is-active", "daemon-reload"]


@pytest.mark.skipif(not hasattr(os, "pidfd_open"), reason="requires Linux pidfd")
def test_talk_waits_for_voice_signal_handler(tmp_path):
    script = tmp_path / ".local/opt/freefall/gui/voice/freefall_voice.py"
    script.parent.mkdir(parents=True)
    heard = tmp_path / "heard"
    script.write_text(
        "import signal, sys, time\n"
        "from pathlib import Path\n"
        "time.sleep(0.4)\n"
        "def accept(signum, frame):\n"
        "    Path(sys.argv[1]).write_text(str(signum))\n"
        "    raise SystemExit(0)\n"
        "signal.signal(signal.SIGRTMIN + 5, accept)\n"
        "time.sleep(8)\n"
    )
    mock_bin = tmp_path / "bin"
    calls = tmp_path / "calls"
    write_executable(
        mock_bin / "systemctl",
        "#!/bin/sh\n"
        'printf "%s\\n" "$2" >> "$FREEFALL_TEST_CALLS"\n'
        'case "$2" in\n'
        "  is-active) exit 0 ;;\n"
        '  show) printf "%s\\n" "$FREEFALL_TEST_PID" ;;\n'
        "  *) exit 92 ;;\n"
        "esac\n",
    )
    child = subprocess.Popen(["/usr/bin/python3", "-I", str(script), str(heard)])
    try:
        subprocess.run(
            ["/bin/sh", str(PACKAGING / "freefall-fedora"), "talk"],
            env=dict(
                os.environ,
                HOME=str(tmp_path),
                PATH=f"{mock_bin}:{os.environ['PATH']}",
                FREEFALL_TEST_PID=str(child.pid),
                FREEFALL_TEST_CALLS=str(calls),
            ),
            timeout=5,
            check=True,
        )
        assert child.wait(timeout=2) == 0
        assert heard.read_text() == str(signal.SIGRTMIN + 5)
        commands = calls.read_text().splitlines()
        assert commands[0] == "is-active"
        assert set(commands[1:]) == {"show"}
    finally:
        if child.poll() is None:
            child.kill()
            child.wait()


@pytest.mark.parametrize(
    ("command", "module", "arguments"),
    [
        ("memory", "personal_memory", ["list"]),
        ("memory", "personal_memory", ["forget", "123"]),
        ("history", "chat_history", ["search", "two words", "more"]),
        ("history", "chat_history", ["clear"]),
    ],
)
def test_launcher_forwards_private_data_commands(tmp_path, command, module, arguments):
    voice = tmp_path / ".local/opt/freefall/gui/voice"
    voice.mkdir(parents=True)
    (voice / f"{module}.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    result = subprocess.run(
        ["/bin/sh", str(PACKAGING / "freefall-fedora"), command, *arguments],
        env=dict(os.environ, HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        check=True,
    )
    import json

    assert json.loads(result.stdout) == arguments


def test_launcher_routes_speaker_to_wake_runtime(tmp_path):
    runtime = tmp_path / ".local/opt/freefall"
    python = runtime / "wake/venv/bin/python"
    write_executable(python, '#!/bin/sh\nprintf "%s\\n" "$@"\n')
    result = subprocess.run(
        ["/bin/sh", str(PACKAGING / "freefall-fedora"), "speaker", "status"],
        env=dict(os.environ, HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines() == [
        "-I",
        str(runtime / "gui/voice/speaker.py"),
        "status",
    ]
