"""This module tests ``python -m eurostat_client``."""

from __future__ import annotations  # For postponed evaluation of annotations

import os  # For the child process environment
import runpy  # For running the package as ``python -m``
import subprocess  # For the --help child run  # ruff: ignore[suspicious-subprocess-import] - runs python -m eurostat_client --help
import sys  # For the arguments, modules and interpreter
from pathlib import Path  # For the repository root

import pytest  # For monkeypatching and output capture

from eurostat_client import Eurostat, cli  # For the client and the CLI module
from eurostat_client import __main__ as entry  # For the ``python -m`` entry module
from fakes import PAYLOAD  # For the dataset answer

ROOT = Path(__file__).resolve().parents[1]


def test_main_module_runs_cli() -> None:
    """This function checks that ``python -m eurostat_client`` runs the console-script entry point."""
    assert vars(entry)["cli"] is cli.cli


def test_python_dash_m(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """This function checks that ``python -m eurostat_client`` runs the CLI."""
    # Imported above; runpy warns when it re-runs a module already loaded.
    monkeypatch.delitem(sys.modules, "eurostat_client.__main__")
    monkeypatch.setattr(cli, "_utf8_pipes", lambda: None)
    monkeypatch.setattr(Eurostat, "dataset_json", lambda *_a, **_k: PAYLOAD)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "dimensions", "x"])
    runpy.run_module("eurostat_client", run_name="__main__")
    assert "geo (Geo)" in capsys.readouterr().out


def test_python_dash_m_help() -> None:
    """This function checks that ``python -m eurostat_client --help`` shows the help and exits 0."""
    result = subprocess.run(
        [sys.executable, "-m", "eurostat_client", "--help"],
        capture_output=True,
        text=True,
        check=False,
        env={
            "PAGER": "cat",
            "PYTHONPATH": str(ROOT / "src"),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
        },
        timeout=120,
    )
    assert result.returncode == 0
    assert "--log_level" in result.stdout + result.stderr
