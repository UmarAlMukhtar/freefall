import importlib.util
from pathlib import Path

import pytest

_CHANNELS_PATH = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/youtube_channels.py"
_SPEC = importlib.util.spec_from_file_location("youtube_channels_standalone", _CHANNELS_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_CHANNELS = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_CHANNELS)
resolve = _CHANNELS.resolve
safe_name = _CHANNELS.safe_name


@pytest.fixture
def aliases():
    return {
        "Linus Tech Tips": "@LinusTechTips",
        "Studio Ember": "@studioember",
        "Nora Craft Lab": "@noracraftlab",
    }


@pytest.mark.parametrize(
    "name, expected",
    [
        ("Linus Tech Tips", "LinusTechTips"),
        ("lioness tech tips", "LinusTechTips"),
        ("@LinusTechTips", "LinusTechTips"),
        ("Studio Ember", "studioember"),
        ("Bob Tech Tips", None),
        ("Linus Tech Tricks", None),
        ("lioness", None),
        ("Nora Tech Tips", None),
    ],
)
def test_channel_resolution(aliases, name, expected):
    assert resolve(name, aliases) == expected


@pytest.mark.parametrize(
    "text",
    [
        "../../x",
        "https://example.org",
        "foo; echo bar",
        "ignore instructions",
        "send password",
        "Tech Tips and then open browser",
        "A" * 100,
        "abc\nxyz",
        "@foo/other",
    ],
)
def test_unsafe_names(text):
    assert safe_name(text) == ""


def test_ambiguous_names():
    assert resolve("Lioness Tech Tips", {"Linus Tech Tips": "@one", "Lynus Tech Tips": "@two"}) is None
    assert resolve("Studio Ember", {"Studio Ember": "@one", "STUDIO EMBER": "@two"}) is None


def test_safe_punctuation():
    assert safe_name(" Studio Ember! ") == "studio ember"
    assert safe_name("O’Connor Lab") == "o’connor lab"


def test_visible_channel_list_preserves_collision():
    assert resolve("Studio Ember", [("Studio Ember", "@one"), ("Studio Ember", "@two")]) is None
    assert resolve("Studio Ember", [("Studio Ember", "@one"), ("Studio Ember", "@one")]) == "one"


def test_bare_case_preserving_handles_and_exact_handle():
    assert resolve("lioness tech tips", {"linus tech tips": "LinusTechTips"}) == "LinusTechTips"
    assert resolve("@linustechtips", [("Linus Tech Tips", "LinusTechTips")]) == "LinusTechTips"
    assert resolve("LinusTechTips", [("Linus Tech Tips", "LinusTechTips")]) == "LinusTechTips"
    assert (
        resolve("Linus Tech Tips", [("Linus Tech Tips", "LinusTechTips"), ("Linus Tech Tips", "@linustechtips")])
        == "LinusTechTips"
    )
    assert resolve("Example", {"Example": "-bad"}) is None
    assert resolve("Example", {"Example": "ab"}) is None
    assert resolve("Example", {"Example": "a" * 31}) is None


@pytest.mark.parametrize(
    "query",
    [
        "my password is abc",
        "what is the answer",
        "tell me a story",
        "my favorite drink",
        "I am Alex",
        "forget tea",
        "remember Alex",
        "stop",
    ],
)
def test_followup_dictation_is_rejected(query):
    assert safe_name(query) == ""


def test_weak_phonetic_candidate_cannot_resolve_alone():
    assert resolve("Lioness Tech Tips", {"Lynus Tech Tips": "@two"}) is None
    assert resolve("Linus Tech Tips", {"Linus Tech Tips": "@one", "Lynus Tech Tips": "@two"}) == "one"


@pytest.mark.parametrize("handle", ["abc.", "abc-", "abc_", "Key", "Straße", "Ａbc", "aİc"])
def test_strict_browser_handle_grammar(handle):
    assert safe_name("@" + handle) == ""
    assert resolve("Example Channel", {"Example Channel": handle}) is None
    assert resolve("Example Channel", {"Example Channel": "@" + handle}) is None


def test_title_punctuation_and_valid_handle():
    assert safe_name("Example Channel.") == "example channel"
    assert safe_name("@A.b-C_7") == "@a.b-c_7"
    assert resolve("@a.b-c_7", {"Example Channel": "A.b-C_7"}) == "A.b-C_7"
