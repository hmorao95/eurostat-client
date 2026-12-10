"""
Public package interface for :mod:`eurostat_client`.

This package wraps the Eurostat dissemination API (EU open statistics) and
unpacks its JSON-stat responses into tidy per-observation rows. The
implementation lives in :mod:`eurostat_client.core`; ``from eurostat_client
import Eurostat`` is enough.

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

from __future__ import annotations

from eurostat_client.core import (
    BASE,
    COMEXT_BASE,
    RATE_LIMIT,
    AsyncEurostat,
    Eurostat,
    ExtractionPendingError,
    MissingCodesWarning,
    build_session,
    main,
)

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
