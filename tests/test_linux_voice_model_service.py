"""Regression tests for local assistant backend selection and packaging."""

import os
from pathlib import Path
import subprocess

import pytest

PACKAGING = Path(__file__).resolve().parents[1] / "clients/linux/packaging"
LAUNCHER = PACKAGING / "freefall-fedora"


def backend(tmp_path, data=None, mode=0o600, args=("backend",)):
    env = dict(os.environ, HOME=str(tmp_path))
    config = tmp_path / ".config/freefall/backend.env"
    if data is not None:
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(data)
        config.chmod(mode)
    return subprocess.run(
        ["/bin/sh", str(LAUNCHER), *args],
        env=env,
        capture_output=True,
        text=True,
    )


def test_backend_uses_local_default_even_if_bundle_missing(tmp_path):
    assert backend(tmp_path).stdout.strip() == "local"
    (tmp_path / ".local/opt/freefall/local").mkdir(parents=True)
    assert backend(tmp_path).stdout.strip() == "local"


@pytest.mark.parametrize("choice", ("local", "chatgpt"))
def test_backend_respects_exact_private_choice(tmp_path, choice):
    result = backend(tmp_path, f"FREEFALL_ASSISTANT_BACKEND={choice}\n".encode())
    assert result.returncode == 0
    assert result.stdout.strip() == choice


@pytest.mark.parametrize(
    ("data", "mode"),
    [
        (b"FREEFALL_ASSISTANT_BACKEND=unknown\n", 0o600),
        (b"FREEFALL_ASSISTANT_BACKEND=chatgpt\nEXTRA=secret\n", 0o600),
        (b"FREEFALL_ASSISTANT_BACKEND=local\n", 0o644),
    ],
)
def test_invalid_backend_fails_closed(tmp_path, data, mode):
    result = backend(tmp_path, data, mode)
    assert result.returncode != 0
    assert not result.stdout


def test_backend_rejects_symlink(tmp_path):
    config = tmp_path / ".config/freefall/backend.env"
    config.parent.mkdir(parents=True)
    target = tmp_path / "target"
    target.write_text("FREEFALL_ASSISTANT_BACKEND=chatgpt\n")
    target.chmod(0o600)
    config.symlink_to(target)
    assert backend(tmp_path).returncode != 0


def test_service_uses_private_unix_socket():
    voice = PACKAGING / "voice"
    model = (voice / "freefall-model.service").read_text()
    assert '--host "%t/freefall-model/brain.sock"' in model
    assert "--alias qwen3-vl-2b --image-max-tokens 256 -ngl 99" in model
    assert "RuntimeDirectoryMode=0700" in model
    assert "UMask=0077" in model
    assert "RestrictAddressFamilies=AF_UNIX" in model
    assert "StandardOutput=null" in model
    assert "StandardError=null" in model
    assert "[Install]" not in model
    assert "service-internal" in (voice / "freefall-voice.service").read_text()
