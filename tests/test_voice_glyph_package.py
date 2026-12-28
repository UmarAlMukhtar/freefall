"""Verify deployment rejects a missing Glyph asset before it touches the installation."""

import os
from pathlib import Path
import shutil
import subprocess


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"


def test_installer_rejects_missing_glyph_qml_before_creating_backup(tmp_path):
    home = tmp_path / "home"
    runtime = home / ".local/opt/freefall"
    for relative in ("bin/freefall-linux", "venv/bin/python", "wake/venv/bin/python"):
        executable = runtime / relative
        executable.parent.mkdir(parents=True, exist_ok=True)
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    source = tmp_path / "source"
    source.mkdir()
    for module in VOICE.glob("*.py"):
        (source / module.name).write_text("# voice module\n")
    shutil.copyfile(VOICE / "install-voice.sh", source / "install-voice.sh")
    state = tmp_path / "state"

    result = subprocess.run(
        ["/usr/bin/bash", str(source / "install-voice.sh")],
        env={**os.environ, "HOME": str(home), "XDG_STATE_HOME": str(state)},
        capture_output=True,
        text=True,
        timeout=10,
    )

    assert result.returncode == 1
    assert result.stderr.strip() == "Voice source missing: FreefallGlyph.qml"
    assert not state.exists()
    assert not (runtime / "gui").exists()
