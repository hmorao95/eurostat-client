"""
This module is the public package interface for :mod:`eurostat_client`.

This package wraps the Eurostat dissemination API (EU open statistics) and
unpacks its JSON-stat responses into tidy per-observation rows. The clients
live in :mod:`eurostat_client.client` and the command line in
:mod:`eurostat_client.cli`; ``from eurostat_client import Eurostat`` is enough.

Exports:
    Eurostat: The client for fetching datasets and describing their dimensions.
    AsyncEurostat: The async (httpx) counterpart of Eurostat.
    build_session: Builds a ``requests`` session with the client's User-Agent.
    ExtractionPendingError: Raised when a big extraction is still being prepared.
    MissingCodesWarning: Issued when requested codes have no observation.
    BASE: The default dissemination API data endpoint.
    COMEXT_BASE: The Comext (international trade) data endpoint.
    RATE_LIMIT: The request rate both clients keep to.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from eurostat_client.cli import main  # For re-exporting the CLI entry point
from eurostat_client.client import (
    BASE,  # For re-exporting the dissemination API base URL
    COMEXT_BASE,  # For re-exporting the Comext base URL
    RATE_LIMIT,  # For re-exporting the rate limit
    AsyncEurostat,  # For re-exporting the async client
    Eurostat,  # For re-exporting the sync client
    build_session,  # For re-exporting the session builder
)
from eurostat_client.exceptions import (
    ExtractionPendingError,  # For re-exporting the pending-extraction error
    MissingCodesWarning,  # For re-exporting the missing-codes warning
)

#: The package version (kept equal to pyproject.toml and CITATION.cff).
__version__ = "0.6.0"

__all__ = [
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
