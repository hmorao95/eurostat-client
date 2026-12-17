"""Shared pytest fixtures: an instant throttle with a fresh history, and logger cleanup."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest
from wrapkit import http

from eurostat_client import cli as es_cli

if TYPE_CHECKING:
    from collections.abc import Iterator


# wrapkit's fixtures: a fresh throttle history and a temporary daily ledger.
pytest_plugins = ["wrapkit.testing"]


@pytest.fixture(autouse=True)
def _instant_throttle(
    monkeypatch: pytest.MonkeyPatch, wrapkit_fresh_throttles: None
) -> None:
    """
    Never sleep in the throttle, and give each test a fresh request history.

    The throttle still runs (and records each request); only its one-second
    wait is skipped, so the tests stay fast. ``test_throttle_spaces_requests``
    checks the real spacing.
    """
    monkeypatch.setattr(http.Throttle, "_shortfall", lambda _self: 0.0)


@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("eurostat_client")
    for handler in list(log.handlers):
        if getattr(handler, es_cli._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)
