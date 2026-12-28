"""Private and bounded history, using disposable state only."""

import importlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.fixture
def history(monkeypatch, tmp_path):
    directory = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    monkeypatch.syspath_prepend(str(directory))
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    module = importlib.import_module("chat_history")
    return module, state / "freefall" / module.FILENAME


def test_remember_explicit_search_and_retrieval(history):
    module, file = history
    assert module.handle("what was our last conversation") == "There are no saved conversations yet."
    assert module.remember("How do plants grow?", "Plants use nutrients and light.")
    assert module.remember("How does gravity work?", "Gravity pulls objects together.")
    assert module.remember("Why are plants green?", "Chlorophyll makes most plants appear green.")
    assert module.retrieve("How do plants grow?") == []
    rows = module.retrieve("What did we discuss about plants?")
    assert len(rows) == 2
    assert "Chlorophyll" in rows[0]
    assert "nutrients" in rows[1]
    assert module.retrieve("What did we discuss about penguins?") == []
    assert "Chlorophyll" in module.handle("What was our last conversation?")
    assert "Gravity" in module.handle("Please search my conversations for gravity.")
    assert "nutrients" in module.handle("What did we talk about plants?")
    assert module.handle("What's on my screen?") is None
    assert stat.S_IMODE(file.stat().st_mode) == 0o600
    assert stat.S_IMODE(file.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize(
    "question,answer",
    [
        ("What's the password?", "A phrase."),
        ("What does a router do?", "My login token is abc."),
        ("Explain gravity", "Call my phone number."),
        ("Explain weather", "The account number is known."),
        ("What happened?", "0012 3456 7890"),
        ("Explain this", "Private address details"),
        ("Type this in the editor", "A private note"),
        ("What was our last conversation?", "Plants use light."),
        ("Why?", "Plants use light."),
        ("What did we discuss earlier?", "Plants use light."),
        ("Remember that I like blue.", "I will remember."),
        ("What is my name?", "Your name is Sam."),
        ("What is gravity?", "x" * 401),
        ("What is gravity?", "First\nsecond"),
    ],
)
def test_sensitive_or_dependent_turn_not_saved(history, question, answer):
    module, file = history
    assert not module.remember(question, answer)
    assert not file.exists()


def test_cli_forget_and_clear_no_automatic_resurrection(history, capsys):
    module, file = history
    assert module.remember("Tell me about stars", "Stars emit light.")
    assert module.remember("Tell me about planets", "Planets orbit stars.")
    assert module.main(["list"]) == 0
    assert "2. Question: Tell me about planets" in capsys.readouterr().out
    assert module.main(["search", "stars"]) == 0
    assert "Stars emit light" in capsys.readouterr().out
    assert module.main(["forget", "1"]) == 0
    assert "Stars emit light" not in str(module.retrieve("What did we discuss about stars?"))
    assert module.main(["clear"]) == 0
    assert not module.retrieve("What did we discuss about planets?")
    assert module.remember("How do magnets work?", "Magnets attract some metals.")
    assert json.loads(file.read_text())["turns"][0]["id"] == 3


def test_bounded_concurrent_writes(history):
    module, file = history
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert all(pool.map(lambda idx: module.remember(f"Which planet was example {idx}?", "A planet."), range(204)))
    turns = json.loads(file.read_text())["turns"]
    assert len(turns) == 200
    assert [turn["id"] for turn in turns] == list(range(5, 205))


def test_corruption_requires_explicit_clear(history):
    module, file = history
    assert module.remember("Explain stars", "Stars emit light.")
    file.write_text("{bad")
    assert module.retrieve("What did we discuss about stars?") == []
    assert not module.remember("Explain planets", "Planets orbit stars.")
    assert file.read_text() == "{bad"
    assert module.main(["clear"]) == 0
    assert module.remember("Explain planets", "Planets orbit stars.")


def test_insecure_file_permissions_and_links(history, tmp_path):
    module, file = history
    assert module.remember("Explain stars", "Stars emit light.")
    file.chmod(0o644)
    assert not module.remember("Explain planets", "Planets orbit stars.")
    assert module.main(["clear"]) == 1
    file.chmod(0o600)
    file.unlink()
    target = tmp_path / "unrelated"
    target.write_text("preserve me")
    target.chmod(0o600)
    file.symlink_to(target)
    assert module.main(["clear"]) == 1
    assert not module.remember("Explain stars", "Stars emit light.")
    assert target.read_text() == "preserve me"
    file.unlink()
    os.link(target, file)
    assert module.main(["clear"]) == 1
    assert target.read_text() == "preserve me"


def test_directory_symlink_refused_without_touching_target(history, tmp_path):
    module, file = history
    file.parent.parent.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    file.parent.symlink_to(other, target_is_directory=True)
    assert not module.remember("Explain stars", "Stars emit light.")
    assert list(other.iterdir()) == []
    assert module.main(["clear"]) == 1


def test_explicit_search_gate_does_not_read_unrelated_requests(history):
    module, file = history
    assert module.is_request("Could you search our conversations for stars?")
    assert module.is_request("What did we talk about last time?")
    assert not module.is_request("What's in my conversation history?")
    assert not module.is_request("Search the web for stars")
    assert module.handle("Search my conversations for password") == "Please search with a non-sensitive topic."
    assert not file.exists()


def test_isolated_cli_entrypoint(history, tmp_path, monkeypatch):
    module, _ = history
    monkeypatch.setenv("HOME", str(tmp_path))
    assert module.remember("Explain stars", "Stars emit light.")
    script = str(Path(module.__file__).resolve())

    def command(operation):
        return subprocess.run(
            [sys.executable, "-I", script, operation],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout

    assert "Stars emit light." in command("list")
    assert "Conversation history cleared." in command("clear")
    assert "No saved conversations matched." in command("list")


def test_automatic_recording_toggle_keeps_explicit_controls(history):
    module, file = history
    assert module.automatic_enabled()
    assert module.remember("What are stars?", "Stars emit light.")
    assert module.set_automatic(False)
    assert not module.automatic_enabled()
    assert not module.remember("What is gravity?", "Gravity pulls objects together.")
    assert module.set_automatic(False)
    assert "Stars emit light." in module.handle("Can you search my conversations for stars?")
    assert len(module.list_items()) == 1
    assert module.clear_items()
    assert not module.automatic_enabled()
    assert not module.remember("What are planets?", "Planets orbit stars.")
    assert module.set_automatic(True)
    assert module.automatic_enabled()
    assert module.set_automatic(True)
    assert module.remember("What are planets?", "Planets orbit stars.")
    assert module.list_items()[0]["id"] == 2
    assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_automatic_marker_permissions_and_invalid_values(history, tmp_path):
    module, file = history
    assert not module.set_automatic("yes")
    assert module.set_automatic(False)
    marker = file.parent / module.OPT_OUT
    assert marker.is_file() and stat.S_IMODE(marker.stat().st_mode) == 0o600
    marker.chmod(0o644)
    assert not module.automatic_enabled()
    assert not module.set_automatic(True)
    assert not module.remember("Explain stars", "Stars emit light.")
    marker.unlink()
    target = tmp_path / "unrelated-opt-out"
    target.touch(mode=0o600)
    marker.symlink_to(target)
    assert not module.automatic_enabled()
    assert not module.set_automatic(True)
    assert not module.set_automatic(False)
    assert not module.remember("Explain stars", "Stars emit light.")
    assert marker.is_symlink() and target.exists()


def test_gtk_api_validated_ids_and_unsafe_reads(history):
    module, file = history
    assert module.remember("Tell me about stars", "Stars emit light.")
    assert module.remember("Tell me about planets", "Planets orbit stars.")
    assert [row["id"] for row in module.list_items()] == [2, 1]
    assert not module.forget_item(True)
    assert not module.forget_item("1")
    assert not module.forget_item(0)
    assert module.forget_item(1)
    assert not module.forget_item(1)
    assert [row["id"] for row in module.list_items()] == [2]
    file.chmod(0o644)
    with pytest.raises(PermissionError):
        module.list_items()
    assert not module.clear_items()
