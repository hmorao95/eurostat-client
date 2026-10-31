"""
Public package interface for :mod:`eurostat_client`.

This package wraps the Eurostat dissemination API (EU open statistics) and
unpacks its JSON-stat responses into tidy per-observation rows. The
implementation lives in :mod:`eurostat_client.core`; ``from eurostat_client
import Eurostat`` is enough.

Exports:
    Eurostat: The client for fetching datasets and describing their dimensions.
    AsyncEurostat: The async (httpx) counterpart of Eurostat.
    build_session: Builds a ``requests`` session with retries and a User-Agent.
    BASE: The default dissemination API data endpoint.
    main: Entry point for the ``python-fire`` command-line interface.
"""

from __future__ import annotations

from eurostat_client.core import BASE, AsyncEurostat, Eurostat, build_session, main

__all__ = ["BASE", "AsyncEurostat", "Eurostat", "build_session", "main"]
