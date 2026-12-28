"""Hermetic opt-in command correction tests."""

import importlib
import json
from pathlib import Path
import stat

import pytest


@pytest.fixture
def learning(monkeypatch, tmp_path):
    scripts = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    return importlib.import_module("command_learning"), tmp_path / "freefall/voice-command-corrections.json"


@pytest.mark.parametrize("prefix", ["I meant ", "I said ", "No, I meant ", "No, I said "])
def test_explicit_correction(learning, prefix):
    module, _ = learning
    assert module.replacement(prefix + "set volume to 40 percent") == "set volume to 40 percent"
    assert module.replacement("set volume to 40 percent") == ""
    assert module.replacement("No, I meant ") == ""


def test_dynamic_numeric_slots_and_privacy(learning):
    module, destination = learning
    source = "set the William to 30 percent"
    target = "set the volume to 30 percent"
    assert module.previous(source) == source.lower()
    assert module.recall(source) == source
    assert module.can_correct(source, target)
    assert not module.can_correct(source, "set the volume to 60 percent")
    assert not destination.exists()
    assert module.remember(source, target)
    assert module.recall("set the William to 40 percent") == "set the volume to 40 percent"
    assert module.recall("set the William to fifty percent") == "set the volume to fifty percent"
    assert (
        module.recall("set the William to 40 percent and delete files")
        == "set the William to 40 percent and delete files"
    )
    assert "william" not in destination.read_text()
    assert "30" not in next(iter(json.loads(destination.read_text()).values()))
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "before,after,subsequent,expected",
    [
        ("pores it", "pause it", "pores it", "pause it"),
        ("what is 2 plows 3", "what is 2 plus 3", "what is 4 plows 5", "what is 4 plus 5"),
        ("what time is eat", "what time is it", "what time is eat", "what time is it"),
        (
            "play my daily mix playlest",
            "play my daily mix playlist",
            "play my daily mix playlest",
            "play my daily mix playlist",
        ),
    ],
)
def test_local_command_corrections(learning, before, after, subsequent, expected):
    module, _ = learning
    assert module.can_correct(before, after)
    assert module.remember(before, after)
    assert module.recall(subsequent) == expected


@pytest.mark.parametrize(
    "before,after",
    [
        ("do not pause it", "pause it"),
        ("what is my password", "what is the date"),
        ("play music and delete files", "play music"),
        ("open spot if i", "open spotify"),
        ("set the William to 40 percent", "set the volume to 30 percent"),
        ("what is 2 plows 3", "what is 2 plus 4"),
        ("play it", "pause it"),
        ("search for cats", "search for dogs"),
        ("play my secret playlist", "play my secret playlist"),
    ],
)
def test_invalid_pairs(learning, before, after):
    module, destination = learning
    assert not module.can_correct(before, after)
    assert not module.remember(before, after)
    assert module.recall(before) == before
    assert not destination.exists()


def test_malformed_state_and_forget(learning):
    module, destination = learning
    assert module.remember("pores it", "pause it")
    key = next(iter(json.loads(destination.read_text())))
    destination.write_text(json.dumps({key: "delete my files"}))
    assert module.recall("pores it") == "pores it"
    assert module.remember("pores it", "pause it")
    destination.chmod(0o644)
    assert module.recall("pores it") == "pores it"
    assert not module.remember("pores it", "pause it")
    unrelated = destination.parent / "unrelated"
    unrelated.write_text("keep")
    assert module.forget()
    assert module.forget()
    assert unrelated.read_text() == "keep"


def test_symlink_is_not_followed(learning, tmp_path):
    module, destination = learning
    destination.parent.mkdir()
    unrelated = tmp_path / "unrelated"
    unrelated.write_text("{}")
    unrelated.chmod(0o600)
    destination.symlink_to(unrelated)
    assert module.recall("pores it") == "pores it"
    assert not module.remember("pores it", "pause it")
    assert module.forget()
    assert unrelated.read_text() == "{}"


def test_single_word_transfer_across_safe_sentence_frames(learning):
    module, destination = learning
    assert module.remember("set the william to 30", "set the volume to 30")
    assert module.recall("turn the william down") == "turn the volume down"
    assert module.recall("raise the william by 10 percent") == "raise the volume by 10 percent"
    assert module.recall("turn the brightness down") == "turn the brightness down"
    assert module.recall("write the william down") == "write the william down"
    assert module.recall("my friend william wants to play music") == "my friend william wants to play music"
    assert "william" not in destination.read_text()
    assert module.remember("what is 2 plows 3", "what is 2 plus 3")
    assert module.recall("calculate 5 plows 8") == "calculate 5 plus 8"


def test_ambiguous_word_transfer_is_disabled(learning):
    module, _ = learning
    assert module.remember("set the william to 30", "set the volume to 30")
    assert module.remember("raise the william by 20", "raise the brightness by 20")
    assert module.recall("turn the william down") == "turn the william down"
    assert module.recall("raise the william by 15") == "raise the brightness by 15"
    assert module.recall("set the william to 40") == "set the volume to 40"


def test_one_off_valid_replacement_and_annual_playlist(learning):
    module, destination = learning
    assert module.valid_target("set the volume to 40 percent")
    assert module.valid_target("pause it")
    assert not module.can_correct("play it", "pause it")
    assert not module.valid_target("open spotify")
    assert not module.valid_target("set the brightness to 0 percent")
    assert not module.valid_target("play my private playlist")
    assert not module.valid_target("what is 2024 plus 2")
    assert module.valid_target("play my 2024 your top songs playlist")
    assert module.remember("play my 2024 your top sungs playlist", "play my 2024 your top songs playlist")
    assert module.recall("play my 2025 your top sungs playlist") == "play my 2025 your top songs playlist"
    assert all("2024" not in value for value in json.loads(destination.read_text()).values())


def test_percent_notation_and_apostrophes(learning):
    module, _ = learning
    assert module.previous("set the william to 30%") == "set the william to 30 percent"
    assert module.previous("set the william to 30 %") == "set the william to 30 percent"
    assert module.previous("set the william to 30 percent") == "set the william to 30 percent"
    assert module.remember("set the william to 30%", "set the volume to 30 percent")
    assert module.recall("Set the William to 50 %") == "set the volume to 50 percent"
    assert module.valid_target("What’s the date?")
    assert module.previous("Don’t pause it") == ""
    assert module.recall("Set the unknown to 50 %") == "Set the unknown to 50 %"


@pytest.mark.parametrize("source", ["paws", "pores"])
def test_standalone_pause_spellings(learning, source):
    module, _ = learning
    assert module.previous(source) == source
    assert not module.can_correct(source, "play")
    assert module.can_correct(source, "pause")
    assert module.remember(source, "pause")
    assert module.recall(source) == "pause"
    assert module.recall(source + " music") == "pause music"
    assert not module.previous("unrelated")


def test_spotify_control_allowlist(learning):
    module, _ = learning
    assert module.valid_target("pause music on spotify")
    assert module.remember("pores music on spotify", "pause music on spotify")
    assert module.recall("pores music on spotify") == "pause music on spotify"
    assert not module.valid_target("open spotify and pause music")
    assert not module.valid_target("pause the private playlist on spotify")
