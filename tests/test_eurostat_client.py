"""
Unit tests for :mod:`eurostat_client`.

The tests never touch the network. A fake ``requests`` session serves a tiny
synthetic JSON-stat payload, so every code path below
:meth:`Eurostat.dataset_json` runs for real. The single ``live`` test, which
calls the real API, is deselected by default (run it with ``-m live``).
"""

from __future__ import annotations

import json
import logging
import re
import runpy
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fire
import pandas as pd
import pytest
import requests
from requests.adapters import HTTPAdapter

import eurostat_client
from eurostat_client import BASE, Eurostat, build_session, core

if TYPE_CHECKING:
    from collections.abc import Iterator

# A tiny synthetic JSON-stat payload: 2 geos x 2 years, two observations.
#   flat 0 -> (DE, 2020) = 10 ;  flat 3 -> (FR, 2021) = 40
PAYLOAD: dict[str, Any] = {
    "id": ["geo", "time"],
    "size": [2, 2],
    "dimension": {
        "geo": {
            "label": "Geo",
            "category": {
                "index": {"FR": 1, "DE": 0},
                "label": {"DE": "Germany", "FR": "France"},
            },
        },
        "time": {
            "label": "Time",
            "category": {"index": {"2020": 0, "2021": 1}},
        },
    },
    "value": {"0": 10, "3": 40},
    "status": {"3": "p"},
}


class _FakeResponse(requests.Response):
    """A :class:`requests.Response` that serves a canned JSON payload."""

    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        """Store the payload to return and the HTTP status."""
        super().__init__()
        self._payload = payload
        self.status_code = status
        self.reason = "Client Error"
        self.url = BASE

    def json(self, **kwargs: Any) -> dict[str, Any]:
        """Return the canned payload."""
        return self._payload


class _FakeSession(requests.Session):
    """A session whose ``get`` records the call and returns a canned response."""

    def __init__(
        self, payload: dict[str, Any] | None = None, status: int = 200
    ) -> None:
        """Store the response to serve and start an empty call log."""
        super().__init__()
        self.payload = PAYLOAD if payload is None else payload
        self.status = status
        self.calls: list[tuple[str, dict[str, Any], float]] = []

    def get(self, url: str | bytes, **kwargs: Any) -> requests.Response:
        """Record the request and return the canned response."""
        self.calls.append((str(url), kwargs["params"], kwargs["timeout"]))
        return _FakeResponse(self.payload, self.status)


def _client(
    payload: dict[str, Any] | None = None, status: int = 200
) -> tuple[Eurostat, _FakeSession]:
    """Return a client wired to a fake session, and the session."""
    session = _FakeSession(payload, status)
    return Eurostat(base=BASE + "/", session=session, timeout=5, lang="fr"), session


def test_unravel_decodes_dimensions() -> None:
    """Flat indices map back to each dimension's code and label, with flags."""
    rows = list(core._tidy(PAYLOAD, include_labels=True))
    assert len(rows) == 2
    by = {(r["geo"], r["time"]): r for r in rows}
    assert by["DE", "2020"]["value"] == 10
    assert by["DE", "2020"]["geo_label"] == "Germany"
    assert by["DE", "2020"]["time_label"] == "2020"  # falls back to the code
    assert "flag" not in by["DE", "2020"]
    assert by["FR", "2021"]["value"] == 40
    assert by["FR", "2021"]["flag"] == "p"


def test_include_labels_false() -> None:
    """Labels are omitted on request."""
    rows = list(core._tidy(PAYLOAD, include_labels=False))
    assert "geo_label" not in rows[0]
    assert set(rows[0]) >= {"geo", "time", "value"}


def test_list_values_skip_nulls() -> None:
    """A list-valued ``value`` is decoded and ``None`` cells are skipped."""
    payload = {**PAYLOAD, "value": [1, None, None, 4], "status": None}
    rows = list(core._tidy(payload, include_labels=False))
    assert [(r["geo"], r["time"], r["value"]) for r in rows] == [
        ("DE", "2020", 1),
        ("FR", "2021", 4),
    ]


def test_client_base_and_session() -> None:
    """The default client targets the data endpoint with a retrying session."""
    es = Eurostat()
    assert es.base.endswith("/data")
    assert es.lang == "en"
    session = build_session()
    assert "eurostat-client" in str(session.headers["User-Agent"])
    adapter = session.get_adapter("https://example.org")
    assert isinstance(adapter, HTTPAdapter)
    assert adapter.max_retries.total == 5


def test_dataset_json_builds_request() -> None:
    """Filters and extra parameters are merged into the query string."""
    es, session = _client()
    payload = es.dataset_json(
        "iww_go_qnave", {"geo": ["DE", "FR"]}, sinceTimePeriod="2020"
    )
    assert payload is PAYLOAD
    url, params, timeout = session.calls[0]
    assert url == f"{BASE}/iww_go_qnave"
    assert params == {
        "format": "JSON",
        "lang": "fr",
        "geo": ["DE", "FR"],
        "sinceTimePeriod": "2020",
    }
    assert timeout == 5


def test_dataset_json_raises_on_http_error() -> None:
    """HTTP errors propagate as :class:`requests.HTTPError`."""
    es, _ = _client(status=400)
    with pytest.raises(requests.HTTPError):
        es.dataset_json("nope")


def test_data_and_iter_data() -> None:
    """``data`` returns the tidy rows that ``iter_data`` yields."""
    es, _ = _client()
    rows = es.data("x", include_labels=False)
    assert rows == list(es.iter_data("x", include_labels=False))
    assert rows[0] == {"geo": "DE", "time": "2020", "value": 10}


def test_dimensions_orders_categories() -> None:
    """Categories come back in index order with labels (or codes)."""
    es, _ = _client()
    dims = es.dimensions("x")
    assert list(dims) == ["geo", "time"]
    assert dims["geo"] == {
        "label": "Geo",
        "categories": {"DE": "Germany", "FR": "France"},
    }
    assert dims["time"]["categories"] == {"2020": "2020", "2021": "2021"}


def test_to_dataframe() -> None:
    """``to_dataframe`` wraps the tidy rows in a DataFrame."""
    es, _ = _client()
    df = es.to_dataframe("x")
    assert isinstance(df, pd.DataFrame)
    assert df.shape == (2, 6)
    assert df["value"].tolist() == [10, 40]


def _cli() -> tuple[core._Cli, _FakeSession]:
    """Return a CLI facade wired to a fake session, and the session."""
    cli = core._Cli()
    cli._es, session = _client()
    return cli, session


def test_cli_data() -> None:
    """``data`` prints JSON rows, honours ``--limit`` and passes filters through."""
    cli, session = _cli()
    out = fire.Fire(
        cli, command=["data", "x", "--geo", "DE", "--limit", "1", "--labels=False"]
    )
    assert json.loads(out) == [{"geo": "DE", "time": "2020", "value": 10}]
    assert session.calls[0][1]["geo"] == "DE"


def test_cli_dimensions_and_categories() -> None:
    """``dimensions`` summarises and ``categories`` lists one dimension."""
    cli, _ = _cli()
    assert (
        fire.Fire(cli, command=["dimensions", "x"])
        == "geo (Geo): 2 categories\ntime (Time): 2 categories"
    )
    assert json.loads(fire.Fire(cli, command=["categories", "x", "geo"])) == {
        "DE": "Germany",
        "FR": "France",
    }
    with pytest.raises(ValueError, match="unknown dimension"):
        cli.categories("x", "nace_r2")


def test_cli_raw() -> None:
    """``raw`` prints the JSON-stat payload."""
    cli, _ = _cli()
    assert json.loads(cli.raw("x")) == PAYLOAD


def test_main_reports_errors(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Expected errors exit with code 1 and a one-line message."""

    def _fail(self: Eurostat, *args: Any, **kwargs: Any) -> dict[str, Any]:
        msg = "404 Client Error"
        raise requests.HTTPError(msg)

    monkeypatch.setattr(Eurostat, "dataset_json", _fail)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "raw", "nope"])
    with pytest.raises(SystemExit) as info:
        core.main()
    assert info.value.code == 1
    assert "404 Client Error" in capsys.readouterr().err


def test_python_dash_m(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``python -m eurostat_client`` runs the CLI."""
    monkeypatch.setattr(Eurostat, "dataset_json", lambda *_a, **_k: PAYLOAD)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "dimensions", "x"])
    runpy.run_module("eurostat_client", run_name="__main__")
    assert "geo (Geo)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


@pytest.fixture(autouse=True)
def _reset_package_logger() -> Iterator[None]:
    """Undo any CLI logging setup a test made, so tests stay independent."""
    yield
    log = logging.getLogger("eurostat_client")
    for handler in list(log.handlers):
        if getattr(handler, core._CLI_HANDLER_FLAG, False):
            log.removeHandler(handler)
            handler.close()
    log.setLevel(logging.NOTSET)


def test_request_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """Each request and its HTTP status are logged at DEBUG."""
    es, _ = _client()
    with caplog.at_level(logging.DEBUG, logger="eurostat_client"):
        es.dataset_json("iww_go_qnave", {"geo": "DE"})
    assert "GET iww_go_qnave" in caplog.text
    assert "'geo': 'DE'" in caplog.text
    assert "HTTP 200 for iww_go_qnave" in caplog.text


def test_data_logs_summary(caplog: pytest.LogCaptureFixture) -> None:
    """A fetch reports the number of observations at INFO."""
    es, _ = _client()
    with caplog.at_level(logging.INFO, logger="eurostat_client"):
        es.data("iww_go_qnave")
    assert "Fetched 2 observations from iww_go_qnave" in caplog.text


def test_configure_logging_rejects_unknown_level() -> None:
    """A misspelled level is a clear error, not a silent default."""
    with pytest.raises(ValueError, match="log_level must be one of"):
        core._configure_logging("loud")


def test_configure_logging_does_not_stack_handlers() -> None:
    """Reconfiguring replaces the CLI handlers instead of adding more."""
    core._configure_logging("INFO")
    core._configure_logging("DEBUG")
    log = logging.getLogger("eurostat_client")
    ours = [h for h in log.handlers if getattr(h, core._CLI_HANDLER_FLAG, False)]
    assert len(ours) == 1
    assert log.level == logging.DEBUG


def test_configure_logging_console_goes_to_stderr(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Console log lines go to stderr so stdout stays pipeable."""
    core._configure_logging("INFO")
    logging.getLogger("eurostat_client").info("hello from the log")
    captured = capsys.readouterr()
    assert "hello from the log" in captured.err
    assert "hello from the log" not in captured.out


def test_configure_logging_file_gets_debug(tmp_path: Path) -> None:
    """The log file records DEBUG lines even when the console is quieter."""
    log_file = tmp_path / "run.log"
    core._configure_logging("WARNING", str(log_file))
    logging.getLogger("eurostat_client").debug("detail for the file")
    text = log_file.read_text(encoding="utf-8")
    assert "eurostat_client - DEBUG - detail for the file" in text


def test_log_file_traceback_has_no_color_codes(tmp_path: Path) -> None:
    """A traceback colored for the console is written plain to the log file."""
    log_file = tmp_path / "run.log"
    core._configure_logging("DEBUG", str(log_file))
    for handler in logging.getLogger("eurostat_client").handlers:
        formatter = getattr(handler, "formatter", None)
        if formatter is not None and hasattr(formatter, "force_color"):
            formatter.force_color = True  # color the console even off a tty
    with pytest.raises(ValueError, match="log_level") as info:
        core._configure_logging("loud")
    logging.getLogger("eurostat_client").debug("failed", exc_info=info.value)
    text = log_file.read_text(encoding="utf-8")
    assert "ValueError: log_level must be one of" in text
    assert "\x1b[" not in text


@pytest.mark.parametrize(
    "command",
    [
        ["--log-level", "info", "dimensions", "x", "--geo", "DE"],
        ["dimensions", "x", "--geo", "DE", "--log-level", "info"],
    ],
)
def test_cli_log_level_flag(
    command: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--log-level works before or after the subcommand, never as a filter."""
    session = _FakeSession()
    monkeypatch.setattr(core, "build_session", lambda: session)
    out = fire.Fire(core._Cli, command=command)
    assert "geo (Geo)" in out
    assert logging.getLogger("eurostat_client").level == logging.INFO
    # The flag is consumed by the CLI, not sent to the API as a query key.
    assert session.calls[0][1] == {"format": "JSON", "lang": "en", "geo": "DE"}
    assert "INFO" not in capsys.readouterr().out


def test_main_writes_traceback_to_log_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On an expected error the log file keeps the full traceback."""
    log_file = tmp_path / "eurostat.log"
    session = _FakeSession(status=404)
    monkeypatch.setattr(core, "build_session", lambda: session)
    monkeypatch.setattr(
        sys, "argv", ["eurostat-client", "--log-file", str(log_file), "raw", "nope"]
    )
    with pytest.raises(SystemExit):
        core.main()
    text = log_file.read_text(encoding="utf-8")
    assert "Command failed" in text
    assert "Traceback" in text


def test_public_api() -> None:
    """The package re-exports the public names."""
    assert eurostat_client.__all__ == ["BASE", "Eurostat", "build_session", "main"]
    assert eurostat_client.main is core.main


def test_version_matches_citation_and_readme() -> None:
    """The pyproject, CITATION.cff and README citation versions agree."""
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


@pytest.mark.live
def test_live_small_request() -> None:
    """The real API returns tidy rows for a tightly filtered request."""
    rows = Eurostat().data(
        "iww_go_qnave",
        {"geo": "DE", "freq": "Q", "unit": "THS_T"},
        sinceTimePeriod="2023",
    )
    assert rows
    assert rows[0]["geo"] == "DE"
