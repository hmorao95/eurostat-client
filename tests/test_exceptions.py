"""Tests for :mod:`eurostat_client.exceptions`."""

from __future__ import annotations

import eurostat_client
from eurostat_client import exceptions


def test_hierarchy() -> None:
    """The exception and warning classes keep their bases and their re-exports."""
    assert issubclass(exceptions.ExtractionPendingError, RuntimeError)
    assert issubclass(exceptions.MissingCodesWarning, UserWarning)
    assert eurostat_client.ExtractionPendingError is exceptions.ExtractionPendingError
    assert eurostat_client.MissingCodesWarning is exceptions.MissingCodesWarning
