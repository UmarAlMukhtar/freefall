"""Cover catalog ambiguity and app window identity for visible Glyph launches."""

import importlib
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest


VOICE = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
sys.path.insert(0, str(VOICE))
try:
    local = importlib.import_module("local_actions")
finally:
    sys.path.pop(0)


def app(name, startup_class="", executable="fixture-app"):
    return SimpleNamespace(
        get_name=lambda: name,
        get_string=lambda key: startup_class if key == "StartupWMClass" else "",
        get_executable=lambda: executable,
        get_boolean=lambda _key: False,
        should_show=lambda: True,
    )


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    apps = {}

    def install(desktop_id, info):
        apps[desktop_id] = info
        (tmp_path / desktop_id).touch()
        return desktop_id, info.get_name(), info

    api = SimpleNamespace(
        DesktopAppInfo=SimpleNamespace(new_from_filename=lambda path: apps[Path(path).name]),
    )
    monkeypatch.setattr(local, "APP_DIRS", (tmp_path,))
    monkeypatch.setattr(local, "gio", lambda: api)
    return install, api


def test_exact_visible_name_cannot_be_shadowed_by_known_alias(catalog):
    install, api = catalog
    official = install("com.microsoft.VSCode.desktop", app("Visual Studio Code", "com.microsoft.VSCode"))
    install("org.example.VSCode.desktop", app("VS Code", "org.example.VSCode"))
    assert local._resolve_app("vs code", api) == official
    assert "More than one app" in local.glyph_entry("vs code")


@pytest.mark.parametrize("spoken", ["calculator", "org.gnome.calculator"])
def test_glyph_rejects_duplicate_visible_label_even_with_alias_or_id(catalog, spoken):
    install, _ = catalog
    install("org.gnome.Calculator.desktop", app("Calculator", "org.gnome.Calculator"))
    install("org.example.Calculator.desktop", app("CALCULATOR.", "Calculator"))
    assert "More than one app" in local.glyph_entry(spoken)


def test_default_browser_cannot_shadow_an_unrelated_literal_match(catalog, monkeypatch):
    install, _ = catalog
    browser = install("brave-browser.desktop", app("Brave Web Browser", "brave-browser"))
    monkeypatch.setattr(local, "_browser_entry", lambda _api: browser)
    assert local.glyph_entry("browser") == browser
    install("org.example.Browser.desktop", app("Browser", "org.example.Browser"))
    assert "More than one app" in local.glyph_entry("browser")


@pytest.mark.parametrize(
    ("spoken", "desktop_id", "label", "actual_class"),
    [
        ("calculator", "org.gnome.Calculator.desktop", "Calculator", "org.gnome.Calculator"),
        ("firefox", "org.mozilla.firefox.desktop", "Firefox", "firefox"),
        ("brave", "brave-browser.desktop", "Brave Web Browser", "brave-browser"),
        ("brave", "com.brave.Browser.desktop", "Brave Web Browser", "brave-browser"),
        ("spotify", "com.spotify.Client.desktop", "Spotify", "spotify"),
        ("vs code", "com.microsoft.VSCode.desktop", "Visual Studio Code", "code"),
    ],
)
def test_unambiguous_aliases_bind_supported_branded_window_classes(catalog, spoken, desktop_id, label, actual_class):
    install, _ = catalog
    entry = install(desktop_id, app(label))
    assert local.glyph_entry(spoken) == entry
    assert local._window_matches({"class": actual_class}, local._glyph_window_keys(*entry))


def test_ordered_file_manager_alias_is_preserved_for_distinct_names(catalog):
    install, _ = catalog
    preferred = install("org.gnome.Nautilus.desktop", app("Files"))
    install("thunar.desktop", app("Thunar"))
    assert local.glyph_entry("file manager") == preferred


@pytest.mark.parametrize("runtime", ["electron", "electron-40", "python3.13", "node", "javaw", "env"])
def test_shared_runtime_and_display_name_cannot_attest_other_window(catalog, monkeypatch, runtime):
    install, _ = catalog
    entry = install("org.example.Lemon.desktop", app("Lemon Notes", "org.example.Lemon", f"/fixture/{runtime}"))
    install("org.example.Peach.desktop", app("Peach Notes", runtime, f"/fixture/{runtime}"))
    unrelated = {"address": "0x123", "pid": 425, "class": runtime, "initialClass": "Lemon Notes"}
    monkeypatch.setattr(local, "_hypr_windows", lambda _: [unrelated])

    assert local.glyph_entry("lemon notes") == entry
    assert not local._window_matches(unrelated, local._glyph_window_keys(*entry))
    assert local.glyph_foreground_identity(entry) is None
    assert local._glyph_window_keys("org.example.Peach.desktop", "Peach Notes", app("Peach Notes", runtime)) == {
        "orgexamplepeach",
    }


def test_declared_class_shared_by_unrelated_catalog_ids_is_ambiguous(catalog):
    install, _ = catalog
    install("org.example.Lemon.desktop", app("Lemon Notes", "org.example.Shared"))
    install("org.example.Peach.desktop", app("Peach Notes", "org.example.Shared"))
    assert "More than one app" in local.glyph_entry("lemon notes")


def test_private_fixture_distinctive_startup_class_is_retained(catalog):
    install, _ = catalog
    entry = install("k-case.desktop", app("Quartz Draft", "org.private.Quartz", "/usr/bin/python3"))
    assert local.glyph_entry("quartz draft") == entry
    assert local._window_matches({"class": "org.private.Quartz"}, local._glyph_window_keys(*entry))
