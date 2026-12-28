"""Coverage of standalone voice math and explicit Calculator launch."""

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "clients/linux/packaging/voice/calculator.py"
spec = importlib.util.spec_from_file_location("voice_calculator", SCRIPT)
calculator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(calculator)


@pytest.mark.parametrize(
    ("utterance", "answer"),
    [
        ("two plus three", "2 + 3 = 5"),
        ("add 2 and 3", "2 + 3 = 5"),
        ("add 2 plus 3.", "2 + 3 = 5"),
        ("What is 22 times five?", "22 × 5 = 110"),
        ("Calculate 3.5 + 2.5", "3.5 + 2.5 = 6"),
        ("Please subtract three from five", "5 − 3 = 2"),
        ("Divide fifteen by three please", "15 ÷ 3 = 5"),
        ("negative two point five plus four", "-2.5 + 4 = 1.5"),
        ("1,000 plus twenty-one", "1000 + 21 = 1021"),
        ("one hundred and twenty plus one", "120 + 1 = 121"),
        ("4/0", "Cannot divide by zero."),
    ],
)
def test_voice_math(utterance, answer):
    assert calculator.calculate(utterance) == answer


@pytest.mark.parametrize(
    "utterance",
    [
        "open calculator",
        "open the file two plus three",
        "add unknown word and 2",
        "calculate two plus three and then delete my files",
        "1 + 2 + 3",
        "multiply two minus three",
        "calculate 1000000000000000000000000000000 plus 2",
        "twenty eleven plus 1",
    ],
)
def test_unrecognized_never_launches(monkeypatch, utterance):
    def should_not_launch(*args, **kwargs):
        pytest.fail("Unexpected Calculator launch")

    monkeypatch.setattr(calculator.subprocess, "Popen", should_not_launch)
    assert calculator.calculate(utterance) is None


@pytest.mark.parametrize(
    "utterance",
    [
        "Open the calculator and add two plus three.",
        "open calculator and calculate 2 + 3",
        "Use calculator to add 2 and 3",
    ],
)
def test_requested_calculator_displays_result(monkeypatch, utterance):
    launches = []
    monkeypatch.setattr(calculator, "systemd_user_available", lambda: False)
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "fixture")
    monkeypatch.setattr(calculator.subprocess, "Popen", lambda argv, **kwargs: launches.append((argv, kwargs)))
    assert calculator.calculate(utterance) == "2 + 3 = 5"
    argv, kwargs = launches[0]
    assert argv == ["/usr/bin/gnome-calculator", "--equation=5"]
    assert kwargs["start_new_session"] is True
    assert "FREEFALL_OWNER_TOKEN" not in kwargs["env"]


def test_launch_failure_still_reports_result(monkeypatch):
    monkeypatch.setattr(calculator, "systemd_user_available", lambda: False)

    def missing(*args, **kwargs):
        raise FileNotFoundError

    monkeypatch.setattr(calculator.subprocess, "Popen", missing)
    assert calculator.calculate("Open calculator and add two plus three") == (
        "2 + 3 = 5. Calculator could not be opened."
    )


def test_systemd_calculator_launch_is_detached(monkeypatch):
    launches = []
    monkeypatch.setattr(calculator, "systemd_user_available", lambda: True)
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "fixture")
    monkeypatch.setattr(calculator.subprocess, "run", lambda argv, **kwargs: launches.append((argv, kwargs)))
    assert calculator.calculate("Open calculator and add two plus three") == "2 + 3 = 5"
    argv, kwargs = launches[0]
    assert argv == [
        "/usr/bin/systemd-run",
        "--user",
        "--collect",
        "--quiet",
        "--service-type=exec",
        "--property=StandardInput=null",
        "--property=StandardOutput=null",
        "--property=StandardError=null",
        "--",
        "/usr/bin/gnome-calculator",
        "--equation=5",
    ]
    assert kwargs["check"] is True
    assert kwargs["timeout"] == 5
    assert kwargs["start_new_session"] is True
    assert "FREEFALL_OWNER_TOKEN" not in kwargs["env"]


def test_failed_systemd_launch_never_falls_back(monkeypatch):
    monkeypatch.setattr(calculator, "systemd_user_available", lambda: True)

    def timed_out(*args, **kwargs):
        raise calculator.subprocess.TimeoutExpired("systemd-run", 5)

    def unexpected(*args, **kwargs):
        pytest.fail("A failed systemd launch must not try a second launch")

    monkeypatch.setattr(calculator.subprocess, "run", timed_out)
    monkeypatch.setattr(calculator.subprocess, "Popen", unexpected)
    assert calculator.calculate("Open calculator and add two plus three") == (
        "2 + 3 = 5. Calculator could not be opened."
    )
