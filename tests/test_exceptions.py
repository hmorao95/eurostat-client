"""This module tests :mod:`eurostat_client.exceptions`."""

from __future__ import annotations  # For postponed evaluation of annotations

import eurostat_client  # For the package-level exports
from eurostat_client import exceptions  # For the exception classes


def test_hierarchy() -> None:
    """This function checks that the exception and warning classes keep their bases and their re-exports."""
    assert issubclass(exceptions.ExtractionPendingError, RuntimeError)
    assert issubclass(exceptions.MissingCodesWarning, UserWarning)
    assert eurostat_client.ExtractionPendingError is exceptions.ExtractionPendingError
    assert eurostat_client.MissingCodesWarning is exceptions.MissingCodesWarning
