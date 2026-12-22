"""No test may depend on whether this machine is connected to swint, or reach what it is connected to."""

import pytest

from swint import client, control, offsets, openclaw, runner_config, tools, watches


@pytest.fixture(autouse=True)
def a_machine_of_its_own(tmp_path, monkeypatch):
    monkeypatch.setattr(client, "CONFIG", tmp_path / "none" / "config.json")
    monkeypatch.setattr(watches, "FOLDER", tmp_path / "watches")
    # nor change what this machine trusts, or its state: these paths are fixed when swint is imported
    monkeypatch.setattr(control, "SETUP", tmp_path / "none" / "control.json")
    monkeypatch.setattr(control, "FOLDER", tmp_path / "control")
    monkeypatch.setattr(client, "SPOOL", tmp_path / "spool")
    monkeypatch.setattr(offsets, "OFFSETS", tmp_path / "offsets.json")
    monkeypatch.setattr(openclaw, "FOLDER", tmp_path / "openclaw")
    monkeypatch.setattr(tools, "which", lambda program: None)  # never this machine's Codex
    monkeypatch.setattr(tools, "steps", lambda kind, session: ([], []))  # test_tools.py tries them
    monkeypatch.setattr(runner_config, "SETUP", tmp_path / "none" / "runner.json")
    monkeypatch.setattr(runner_config, "LOGIN", tmp_path / "none" / "runner-login.json")
    monkeypatch.setattr(runner_config, "FOLDER", tmp_path / "none" / "runner-state")
    monkeypatch.setenv("SWINT_URL", "https://swint.invalid")
    monkeypatch.setenv("SWINT_API_KEY", "swint_test_key")
    monkeypatch.delenv("SWINT_CA", raising=False)
