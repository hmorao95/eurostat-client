"""This module provides shared pytest fixtures: an instant throttle with a fresh history, and logger cleanup."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For resetting the package logger
from typing import TYPE_CHECKING  # For imports needed only by the type checker

import pytest  # For fixtures and monkeypatching
from wrapkit import http  # For the throttle made instant

from eurostat_client import cli as es_cli  # For the CLI's handler flag

if TYPE_CHECKING:
    from collections.abc import Iterator  # For the fixture's return type


# wrapkit's fixtures: a fresh throttle history and a temporary daily ledger.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def _instant_throttle(
    monkeypatch: pytest.MonkeyPatch, wrapkit_fresh_throttles: None
) -> None:
    """
    This function makes the throttle never sleep, and gives each test a fresh request history.

    The throttle still runs (and records each request); only its one-second
    wait is skipped, so the tests stay fast. ``test_throttle_spaces_requests``
    checks the real spacing.
    """
    monkeypatch.setattr(http.Throttle, "_shortfall", lambda _self: 0.0)


@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """This function undoes any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("eurostat_client")
    for handler in list(log.handlers):
        if getattr(handler, es_cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)
