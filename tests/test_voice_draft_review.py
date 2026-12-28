"""Exercise the public launch review dispatch without opening a card."""

import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def review_module():
    voice = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice"
    spec = importlib.util.spec_from_file_location("draft_review_under_test", voice / "gesture_review.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("countdown", [True, False])
def test_draft_variant_reviews_app_and_unsent_typing(review_module, monkeypatch, countdown):
    target = object()
    cancel = object()
    countdown_callback = object() if countdown else None
    captured = []
    monkeypatch.setattr(review_module, "_review", lambda *args, **kwargs: captured.append((args, kwargs)) or True)
    assert review_module.review_launch(
        target, "GNOME Text Editor", cancelled=cancel, countdown_allowed=countdown_callback, draft=True
    )
    assert captured == [
        (
            (target, None),
            {
                "description": "Type in empty draft · No submit",
                "cancelled": cancel,
                "timeout": 15.0,
                "countdown_allowed": countdown_callback,
                "launch_name": "GNOME Text Editor",
                "launch_draft": True,
            },
        )
    ]
    assert review_module.COUNTDOWN_SECONDS == 5


@pytest.mark.parametrize("display_name", ["", "Name\nwith newline", " leading space", "x" * 65])
def test_draft_variant_refuses_invalid_app_name(review_module, monkeypatch, display_name):
    monkeypatch.setattr(review_module, "_review", lambda *_args, **_kwargs: pytest.fail("Unexpected review"))
    assert not review_module.review_launch(object(), display_name, cancelled=lambda: False, draft=True)


def test_ordinary_launch_keeps_existing_review_contract(review_module, monkeypatch):
    captured = {}
    monkeypatch.setattr(review_module, "_review", lambda *_args, **kwargs: captured.update(kwargs) or True)
    assert review_module.review_launch(object(), "Thunar", cancelled=lambda: False)
    assert captured["description"] == "Open or focus the installed app"
    assert "launch_draft" not in captured
