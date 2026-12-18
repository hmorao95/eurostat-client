"""This module tests the package interface: exports and versions."""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For finding the version strings
from pathlib import Path  # For the repository files

import eurostat_client  # For the version and the public names
from eurostat_client import Eurostat  # For the client's async alias
from eurostat_client import cli as es_cli  # For the CLI entry point


def test_public_api() -> None:
    """This function checks that the package re-exports the public names."""
    assert eurostat_client.__all__ == [
        "BASE",
        "COMEXT_BASE",
        "RATE_LIMIT",
        "AsyncEurostat",
        "Eurostat",
        "ExtractionPendingError",
        "MissingCodesWarning",
        "build_session",
        "main",
    ]
    assert eurostat_client.main is es_cli.main
    assert Eurostat.AsyncAPI is eurostat_client.AsyncEurostat


def test_version_matches_citation_and_readme() -> None:
    """This function checks that the pyproject, CITATION.cff, README citation and package versions agree."""
    root = Path(__file__).resolve().parents[1]
    pyproject = (root / "pyproject.toml").read_text("utf-8")
    citation = (root / "CITATION.cff").read_text("utf-8")
    readme = (root / "README.md").read_text("utf-8")
    version = next(
        line.split('"')[1]
        for line in pyproject.splitlines()
        if line.startswith("version = ")
    )
    assert f'version: "{version}"' in citation
    assert re.search(rf"\(version {re.escape(version)}\)", readme)
    assert eurostat_client.__version__ == version
