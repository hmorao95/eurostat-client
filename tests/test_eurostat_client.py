"""
Unit tests for :mod:`eurostat_client`.

The tests never touch the network. A fake ``requests`` session serves a tiny
synthetic JSON-stat payload, so every code path below
:meth:`Eurostat.dataset_json` runs for real. The single ``live`` test, which
calls the real API, is deselected by default (run it with ``-m live``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import runpy
import sys
import time
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Any

import fire
import httpx
import pandas as pd
import polars as pl
import pytest
import requests
from requests.adapters import HTTPAdapter
from wrapkit import http

import eurostat_client
from eurostat_client import (
    BASE,
    COMEXT_BASE,
    RATE_LIMIT,
    AsyncEurostat,
    Eurostat,
    ExtractionPendingError,
    MissingCodesWarning,
    build_session,
    core,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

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


@pytest.fixture(autouse=True)
def _instant_throttle(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Never sleep in the throttle, and give each test a fresh request history.

    The throttle still runs (and records each request); only its one-second
    wait is skipped, so the tests stay fast. ``test_throttle_spaces_requests``
    checks the real spacing.
    """
    monkeypatch.setattr(http, "_SHARED", {})
    monkeypatch.setattr(http.Throttle, "_shortfall", lambda _self: 0.0)


_PENDING = {
    "warning": {
        "status": 413,
        "label": "ASYNCHRONOUS_RESPONSE. Your request will be treated "
        "asynchronously. Please try again later.",
    }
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


class _SequenceSession(_FakeSession):
    """A fake session that serves a list of ``(status, payload, headers)``."""

    def __init__(
        self, answers: list[tuple[int, dict[str, Any], dict[str, str]]]
    ) -> None:
        """Store the answers, served in order (the last one repeats)."""
        super().__init__()
        self.answers = answers

    def get(self, url: str | bytes, **kwargs: Any) -> requests.Response:
        """Record the request and serve the next answer."""
        self.calls.append((str(url), kwargs["params"], kwargs["timeout"]))
        status, payload, headers = self.answers[
            min(len(self.calls), len(self.answers)) - 1
        ]
        resp = _FakeResponse(payload, status)
        resp.headers.update(headers)
        return resp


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
    """The default client targets the data endpoint; retries are wrapkit's."""
    es = Eurostat()
    assert es.base.endswith("/data")
    assert es.lang == "en"
    session = build_session()
    assert "eurostat-client" in str(session.headers["User-Agent"])
    # The session itself does not retry: get_with_retries does, throttled.
    adapter = session.get_adapter("https://example.org")
    assert isinstance(adapter, HTTPAdapter)
    assert adapter.max_retries.total == 0
    assert core._RETRY_POLICY.max_retries == 5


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
    assert eurostat_client.main is core.main
    assert Eurostat.AsyncAPI is eurostat_client.AsyncEurostat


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


# The README's Comext example: EU monthly imports of CN8 27101999 (lubricating
# and other heavy oils) from the UAE and Qatar.
COMEXT_FILTERS: dict[str, Any] = {
    "reporter": "EU",
    "partner": ["AE", "QA"],
    "product": "27101999",
    "flow": "1",
    "freq": "M",
    "indicators": ["QUANTITY_IN_100KG", "VALUE_IN_EUROS"],
}


@pytest.mark.live
def test_live_comext_cn8() -> None:
    """Comext serves EU monthly CN8 imports; a code without data is warned about."""
    es = Eurostat.comext()
    df = es.to_dataframe(
        "DS-045409", COMEXT_FILTERS, sinceTimePeriod="2022-01", tidy=True
    )
    assert df.columns.tolist() == [
        "date",
        "freq",
        "reporter",
        "partner",
        "product",
        "flow",
        "indicators",
        "value",
        "unit",
    ]
    assert set(df["partner"]) == {"AE", "QA"}
    assert set(df["indicators"]) == {"QUANTITY_IN_100KG", "VALUE_IN_EUROS"}
    assert df["date"].min() == pd.Timestamp("2022-01-01")
    # Comext echoes EXT_EU27_2020 as a partner category but sends no values.
    partners = {**COMEXT_FILTERS, "partner": ["AE", "EXT_EU27_2020"]}
    with pytest.warns(MissingCodesWarning, match="EXT_EU27_2020"):
        rows = es.data(
            "DS-045409", partners, sinceTimePeriod="2025-01", untilTimePeriod="2025-06"
        )
    assert all(r["partner"] == "AE" for r in rows)


# --------------------------------------------------------------------------- #
# Tidy output
# --------------------------------------------------------------------------- #
# A quarterly payload with a unit dimension: freq x unit x geo x time.
#   flat = unit * 4 + geo * 2 + time (freq has one category)
PAYLOAD_UNITS: dict[str, Any] = {
    "id": ["freq", "unit", "geo", "time"],
    "size": [1, 2, 2, 2],
    "role": {"time": ["time"], "geo": ["geo"]},
    "dimension": {
        "freq": {"label": "Frequency", "category": {"index": {"Q": 0}}},
        "unit": {
            "label": "Unit",
            "category": {
                "index": {"PCH": 0, "I15": 1},
                "label": {"PCH": "Percentage change", "I15": "Index, 2015=100"},
            },
        },
        "geo": {"label": "Geo", "category": {"index": {"DE": 0, "FR": 1}}},
        "time": {"label": "Time", "category": {"index": {"2020-Q1": 0, "2020-Q2": 1}}},
    },
    # (PCH,DE,Q1) (PCH,DE,Q2) (PCH,FR,Q2) (I15,DE,Q1) (I15,FR,Q1 non-numeric)
    "value": {"0": 1.5, "1": 2, "3": 4, "4": 100, "6": "n/a"},
    "status": {"1": "p"},
}

TIDY_COLUMNS = ["date", "freq", "geo", "value", "unit"]


def test_tidy_columns_dtypes_and_order() -> None:
    """``tidy=True`` gives date, dimensions, value, unit with the shared dtypes."""
    es, _ = _client(PAYLOAD_UNITS)
    df = es.to_dataframe("x", tidy=True)
    assert df.columns.tolist() == TIDY_COLUMNS
    assert df["date"].dtype == "datetime64[ns]"
    assert df["value"].dtype == "float64"
    for col in ("freq", "geo", "unit"):
        assert isinstance(df[col].dtype, pd.StringDtype)
    # Sorted by the dimensions, then unit, then date; the "n/a" row is kept.
    assert list(zip(df["geo"], df["unit"], df["date"].dt.month, strict=True)) == [
        ("DE", "I15", 1),
        ("DE", "PCH", 1),
        ("DE", "PCH", 4),
        ("FR", "I15", 1),
        ("FR", "PCH", 4),
    ]
    assert df["value"].iloc[:3].tolist() == [100.0, 1.5, 2.0]
    assert pd.isna(df["value"].iloc[3])
    assert df.index.tolist() == list(range(5))


def test_tidy_unit_na_without_unit_dimension() -> None:
    """A dataset without a ``unit`` dimension gets ``<NA>`` units."""
    es, _ = _client()
    df = es.to_dataframe("x", tidy=True, include_labels=True)
    assert df.columns.tolist() == ["date", "geo", "value", "unit"]
    assert df["unit"].isna().all()
    assert df["date"].tolist() == [
        pd.Timestamp("2020-01-01"),
        pd.Timestamp("2021-01-01"),
    ]


def test_default_shape_unchanged() -> None:
    """Without ``tidy`` the frame keeps codes, labels and flags as before."""
    es, _ = _client(PAYLOAD_UNITS)
    df = es.to_dataframe("x")
    assert df.columns.tolist() == [
        "freq",
        "freq_label",
        "unit",
        "unit_label",
        "geo",
        "geo_label",
        "time",
        "time_label",
        "value",
        "flag",
    ]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("2022", "2022-01-01"),
        ("2022-S2", "2022-07-01"),
        ("2022-Q3", "2022-07-01"),
        ("2022Q4", "2022-10-01"),
        ("2022-03", "2022-03-01"),
        ("2022M11", "2022-11-01"),
        ("2022-W01", "2022-01-03"),
        ("2022-03-15", "2022-03-15"),
    ],
)
def test_period_start(code: str, expected: str) -> None:
    """Every Eurostat time code maps to the start of its period."""
    assert core._period_start(code) == pd.Timestamp(expected).to_pydatetime()


@pytest.mark.parametrize("code", ["2022-13", "2022-W60", "total", ""])
def test_period_start_unknown(code: str) -> None:
    """Unparsable or impossible codes give no date."""
    assert core._period_start(code) is None


def test_snake_and_time_dim() -> None:
    """Dimension ids are snake-cased; the time role falls back to ``time``."""
    assert core._snake("nace_r2") == "nace_r2"
    assert core._snake("RegioS") == "regio_s"
    assert core._time_dim({"role": {"time": ["TIME_PERIOD"]}}) == "TIME_PERIOD"
    assert core._time_dim({}) == "time"


# --------------------------------------------------------------------------- #
# Polars
# --------------------------------------------------------------------------- #
def test_as_polars() -> None:
    """``as_polars=True`` returns a polars frame with the same columns."""
    es, _ = _client(PAYLOAD_UNITS)
    out = es.to_dataframe("x", tidy=True, as_polars=True)
    assert isinstance(out, pl.DataFrame)
    assert out.columns == TIDY_COLUMNS
    assert out.height == 5
    es, _ = _client()
    default = es.to_dataframe("x", as_polars=True)
    assert isinstance(default, pl.DataFrame)
    assert "geo_label" in default.columns


def test_as_polars_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without polars the error names the extra to install."""
    monkeypatch.setitem(sys.modules, "polars", None)
    es, _ = _client()
    with pytest.raises(ImportError, match=r'pip install "eurostat-client\[polars\]"'):
        es.to_dataframe("x", as_polars=True)


def test_to_dataframes_sync() -> None:
    """``to_dataframes`` fetches each dataset with its own filters."""
    es, session = _client()
    frames = es.to_dataframes({"a": {"geo": "DE"}, "b": None}, tidy=True)
    assert list(frames) == ["a", "b"]
    assert frames["a"].columns.tolist() == ["date", "geo", "value", "unit"]
    assert session.calls[0][1]["geo"] == "DE"
    assert "geo" not in session.calls[1][1]
    polars_frames = es.to_dataframes(["a"], as_polars=True)
    assert isinstance(polars_frames["a"], pl.DataFrame)


# --------------------------------------------------------------------------- #
# Parquet and incremental updates
# --------------------------------------------------------------------------- #
def test_to_parquet_round_trip(tmp_path: Path) -> None:
    """The Parquet file reads back equal to the frame, in both shapes."""
    # Numeric values, no flags: pandas versions disagree on how a partly missing
    # object column (``flag``) reads back (None or NaN), which is not ours to test.
    numeric = {**PAYLOAD_UNITS, "value": {"0": 1.5, "1": 2.0, "4": 100.0}, "status": {}}
    es, _ = _client(numeric)
    for tidy in (False, True):
        path = es.to_parquet(tmp_path / f"x{tidy}.parquet", "x", tidy=tidy)
        assert path.exists()
        pd.testing.assert_frame_equal(
            pd.read_parquet(path), es.to_dataframe("x", tidy=tidy)
        )


def _revised(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with one value revised and one added."""
    values = dict(payload["value"])
    values["0"] = 1.6  # revised (PCH, DE, Q1)
    values["2"] = 3  # new (PCH, FR, Q1)
    values.pop("4")  # (I15, DE, Q1) no longer in the pull: kept as history
    return {**payload, "value": values}


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_cycle(tmp_path: Path, shape: str) -> None:
    """First run writes all, a rerun is a no-op, a revision is upserted."""
    tidy = shape == "tidy"
    es, session = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    first = es.update_csv(path, "x", tidy=tidy)
    assert len(first) == 5
    written = path.read_text("utf-8")

    # Idempotent: the CSV round trip does not make rows look new or revised.
    assert es.update_csv(path, "x", tidy=tidy).empty
    assert path.read_text("utf-8") == written

    session.payload = _revised(PAYLOAD_UNITS)
    changed = es.update_csv(str(path), "x", tidy=tidy)
    assert sorted(changed["value"].tolist()) == [1.6, 3.0]
    stored = pd.read_csv(path)
    assert len(stored) == 6  # 5 old + 1 new; the dropped row is kept
    assert 100.0 in stored["value"].tolist()
    assert 1.5 not in stored["value"].tolist()
    assert es.update_csv(path, "x", tidy=tidy).empty


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_zero_byte_file_is_a_first_run(tmp_path: Path, shape: str) -> None:
    """A zero-byte stored CSV counts as no prior extract instead of raising."""
    tidy = shape == "tidy"
    es, _ = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    path.write_bytes(b"")
    assert len(es.new_observations(path, "x", tidy=tidy)) == 5
    assert len(es.update_csv(path, "x", tidy=tidy)) == 5
    assert len(pd.read_csv(path)) == 5
    assert es.update_csv(path, "x", tidy=tidy).empty


# An empty pull (HTTP 200, no observations), as when polling before new data.
EMPTY_PAYLOAD: dict[str, Any] = {
    "id": ["geo", "time"],
    "size": [1, 0],
    "dimension": {
        "geo": {"category": {"index": {"DE": 0}}},
        "time": {"category": {"index": {}}},
    },
    "value": {},
}


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_empty_pull_leaves_file_untouched(
    tmp_path: Path, shape: str
) -> None:
    """An empty fresh pull reports no new rows and leaves the CSV as it is."""
    tidy = shape == "tidy"
    es, session = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", tidy=tidy)
    written = path.read_text("utf-8")
    session.payload = EMPTY_PAYLOAD
    assert es.update_csv(path, "x", tidy=tidy).empty
    assert es.new_observations(path, "x", tidy=tidy).empty
    assert path.read_text("utf-8") == written


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_empty_first_pull_writes_nothing(tmp_path: Path, shape: str) -> None:
    """An empty first pull writes no file, so the next real pull is a first run."""
    tidy = shape == "tidy"
    es, session = _client(EMPTY_PAYLOAD)
    path = tmp_path / "x.csv"
    assert es.update_csv(path, "x", tidy=tidy).empty
    assert not path.exists()
    session.payload = PAYLOAD_UNITS
    assert len(es.update_csv(path, "x", tidy=tidy)) == 5
    assert len(pd.read_csv(path)) == 5


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_columnless_file_is_no_prior_extract(
    tmp_path: Path, shape: str
) -> None:
    """A stored CSV without columns (only a blank line) counts as no extract."""
    tidy = shape == "tidy"
    es, _ = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    path.write_text("\n", "utf-8")
    assert len(es.new_observations(path, "x", tidy=tidy)) == 5
    assert len(es.update_csv(path, "x", tidy=tidy)) == 5
    assert len(pd.read_csv(path)) == 5
    assert es.update_csv(path, "x", tidy=tidy).empty


def test_update_csv_flag_revision(tmp_path: Path) -> None:
    """A changed status flag alone counts as a revision."""
    es, session = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x")
    # The provisional flag changes to an estimate ...
    session.payload = {**PAYLOAD_UNITS, "status": {"1": "e"}}
    changed = es.update_csv(path, "x")
    assert changed["time"].tolist() == ["2020-Q2"]
    assert changed["flag"].tolist() == ["e"]
    # ... then disappears (the fresh frame has no flag column at all).
    session.payload = {**PAYLOAD_UNITS, "status": {}}
    changed = es.update_csv(path, "x")
    assert changed["geo"].tolist() == ["DE"]
    assert "flag" not in changed
    assert pd.read_csv(path)["flag"].isna().all()
    assert es.update_csv(path, "x").empty


def test_update_csv_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Each outcome is logged at INFO."""
    es, session = _client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    with caplog.at_level(logging.INFO, logger="eurostat_client"):
        es.update_csv(path, "x")
        es.update_csv(path, "x")
        session.payload = _revised(PAYLOAD_UNITS)
        es.update_csv(path, "x")
    text = caplog.text
    assert "with 5 rows" in text
    assert "is already up to date" in text
    assert "Upserted 2 new/revised rows" in text
    assert "(6 rows total)" in text


def test_new_observations(tmp_path: Path) -> None:
    """Only rows missing from the extract (and, optionally, revisions) return."""
    es, session = _client(PAYLOAD_UNITS)
    existing = es.to_dataframe("x", tidy=True)
    session.payload = _revised(PAYLOAD_UNITS)
    new = es.new_observations(existing, "x", tidy=True)
    assert new.columns.tolist() == TIDY_COLUMNS
    assert sorted(new["value"].tolist()) == [1.6, 3.0]
    only_new = es.new_observations(existing, "x", tidy=True, include_revisions=False)
    assert only_new["value"].tolist() == [3.0]
    # From a CSV path, and a missing file counts as an empty extract.
    path = tmp_path / "x.csv"
    existing.to_csv(path, index=False)
    assert len(es.new_observations(path, "x", tidy=True)) == 2
    assert len(es.new_observations(tmp_path / "none.csv", "x", tidy=True)) == 5


def test_csv_round_trip_keeps_text_codes(tmp_path: Path) -> None:
    """Codes that look numeric or like NA survive the CSV round trip."""
    payload = {
        "id": ["geo", "time"],
        "size": [2, 1],
        "dimension": {
            "geo": {"category": {"index": {"NA": 0, "01": 1}}},
            "time": {"category": {"index": {"2020": 0}}},
        },
        "value": [1, 2],
    }
    es, _ = _client(payload)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", include_labels=False)
    prior = core._read_existing(path, es.to_dataframe("x", include_labels=False))
    assert prior["geo"].tolist() == ["NA", "01"]
    assert prior["value"].tolist() == [1, 2]
    assert es.update_csv(path, "x", include_labels=False).empty


def test_select_new_other_shape_is_all_new() -> None:
    """A prior extract without the key columns makes every row new."""
    fresh = pd.DataFrame({"geo": ["DE"], "value": [1.0]})
    other = pd.DataFrame({"country": ["DE"], "value": [1.0]})
    assert len(core._select_new(fresh, other, ["geo"])) == 1


# --------------------------------------------------------------------------- #
# CLI: --tidy, to-parquet, update-csv
# --------------------------------------------------------------------------- #
def test_cli_tidy_and_writers(tmp_path: Path) -> None:
    """The CLI passes ``--tidy`` through and writes Parquet and CSV extracts."""
    cli = core._Cli()
    cli._es, _ = _client(PAYLOAD_UNITS)
    out = fire.Fire(cli, command=["data", "x", "--tidy", "--limit", "2"])
    assert out.splitlines()[0].split() == TIDY_COLUMNS
    assert len(out.splitlines()) == 3

    target = tmp_path / "x.parquet"
    msg = fire.Fire(cli, command=["to-parquet", str(target), "x", "--tidy"])
    assert msg == f"Wrote {target}"
    assert pd.read_parquet(target).columns.tolist() == TIDY_COLUMNS

    csv = tmp_path / "x.csv"
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x", "--labels=False"])
    assert msg == f"Wrote 5 new/revised rows -> {csv}"
    assert "geo_label" not in pd.read_csv(csv).columns
    msg = fire.Fire(cli, command=["update-csv", str(csv), "x", "--labels=False"])
    assert msg.startswith("Wrote 0 new/revised rows")


# --------------------------------------------------------------------------- #
# Async client
# --------------------------------------------------------------------------- #
def _mock_client(
    payload: dict[str, Any] | None = None,
    calls: list[httpx.Request] | None = None,
) -> httpx.AsyncClient:
    """Return an ``httpx.AsyncClient`` that serves ``payload`` for any request."""
    body = PAYLOAD if payload is None else payload

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_async_matches_sync() -> None:
    """Every async read method returns exactly what the sync client returns."""
    es, _ = _client(PAYLOAD_UNITS)
    calls: list[httpx.Request] = []

    async def run() -> None:
        """Compare each async method with its sync twin."""
        client = _mock_client(PAYLOAD_UNITS, calls)
        async with AsyncEurostat(BASE + "/", client=client, lang="fr") as aes:
            assert await aes.dataset_json("x") == PAYLOAD_UNITS
            assert await aes.data("x") == es.data("x")
            assert await aes.dimensions("x") == es.dimensions("x")
            pd.testing.assert_frame_equal(
                await aes.to_dataframe("x"), es.to_dataframe("x")
            )
            pd.testing.assert_frame_equal(
                await aes.to_dataframe("x", tidy=True), es.to_dataframe("x", tidy=True)
            )
            out = await aes.to_dataframe("x", tidy=True, as_polars=True)
            assert isinstance(out, pl.DataFrame)
            rows = [r async for r in aes.iter_data("x", {"geo": ["DE", "FR"]})]
            assert len(rows) == 5

    asyncio.run(run())
    # Same query as the sync client: format, lang, repeated filter keys.
    params = calls[-1].url.params
    assert params["format"] == "JSON"
    assert params["lang"] == "fr"
    assert params.get_list("geo") == ["DE", "FR"]
    assert str(calls[-1].url).startswith(f"{BASE}/x?")


def test_async_to_dataframes_respects_concurrency() -> None:
    """``to_dataframes`` overlaps requests but never exceeds ``max_concurrency``."""
    state = {"now": 0, "peak": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        """Serve the payload slowly, tracking how many requests overlap."""
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return httpx.Response(200, json=PAYLOAD)

    async def run() -> dict[str, pd.DataFrame]:
        """Fetch six datasets at once."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(client=client, max_concurrency=2) as aes:
            return await aes.to_dataframes([f"d{i}" for i in range(6)], tidy=True)

    frames = asyncio.run(run())
    assert list(frames) == [f"d{i}" for i in range(6)]
    assert state["peak"] == 2
    es, _ = _client()
    pd.testing.assert_frame_equal(frames["d0"], es.to_dataframe("x", tidy=True))


def test_async_to_dataframes_polars() -> None:
    """``as_polars`` works for the concurrent bulk fetch too."""

    async def run() -> dict[str, pl.DataFrame]:
        """Fetch one dataset as polars."""
        async with AsyncEurostat(client=_mock_client()) as aes:
            return await aes.to_dataframes({"a": {"geo": "DE"}}, as_polars=True)

    assert isinstance(asyncio.run(run())["a"], pl.DataFrame)


def test_async_client_lifecycle() -> None:
    """An owned client is created lazily and closed; a caller's is left open."""

    async def run() -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        """Open and close an owned and a caller-supplied client."""
        owned = AsyncEurostat()
        client = owned._http()
        assert owned._http() is client
        assert client.headers["User-Agent"] == core._USER_AGENT
        await owned.aclose()
        assert owned._client is None
        await owned.aclose()  # closing twice is harmless
        mine = _mock_client()
        async with AsyncEurostat(client=mine):
            pass
        return client, mine

    owned_client, caller_client = asyncio.run(run())
    assert owned_client.is_closed
    assert not caller_client.is_closed


def test_async_rejects_bad_concurrency() -> None:
    """``max_concurrency`` must be positive."""
    with pytest.raises(ValueError, match="max_concurrency"):
        AsyncEurostat(max_concurrency=0)


def test_async_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """429/5xx and transport errors are retried, then the last error surfaces."""
    sleeps: list[float] = []

    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        """Record the delay instead of waiting it out."""
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(http, "_jitter", lambda: 1.0)
    attempts = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            msg = "boom"
            raise httpx.ConnectError(msg, request=request)
        if attempts["n"] == 2:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json=PAYLOAD)

    def always_500(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    def always_down(request: httpx.Request) -> httpx.Response:
        msg = "down"
        raise httpx.ConnectError(msg, request=request)

    async def run(handler: Callable[[httpx.Request], httpx.Response]) -> dict[str, Any]:
        """Fetch one payload through a client backed by ``handler``."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(client=client) as aes:
            return await aes.dataset_json("x")

    turns = {"n": 0}
    real_turn = http.AsyncThrottle.await_turn

    async def counted(self: http.AsyncThrottle) -> None:
        """Count every wait on the throttle."""
        turns["n"] += 1
        await real_turn(self)

    monkeypatch.setattr(http.AsyncThrottle, "await_turn", counted)
    assert asyncio.run(run(flaky)) == PAYLOAD
    assert sleeps == [0.8, 7.0]
    assert turns["n"] == 3  # every attempt waited on the throttle
    sleeps.clear()
    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(run(always_500))
    assert sleeps == [0.8, 1.6, 3.2, 6.4, 12.8]
    with pytest.raises(httpx.ConnectError):
        asyncio.run(run(always_down))


def _count_waits(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Count calls to the sync throttle's ``wait``; return the live counter."""
    waits = {"n": 0}
    real_wait = http.Throttle.wait

    def counted(self: http.Throttle) -> None:
        """Count, then wait as usual."""
        waits["n"] += 1
        real_wait(self)

    monkeypatch.setattr(http.Throttle, "wait", counted)
    return waits


def test_sync_retries_are_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync retries wait on the throttle and honour ``Retry-After`` in full."""
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(http, "_jitter", lambda: 1.0)
    waits = _count_waits(monkeypatch)
    session = _SequenceSession(
        [(503, {}, {}), (429, {}, {"Retry-After": "90"}), (200, PAYLOAD, {})]
    )
    es = Eurostat(session=session)
    assert es.dataset_json("x") == PAYLOAD
    assert sleeps == [0.8, 90.0]
    assert waits["n"] == 3
    # A Retry-After beyond two minutes is not retried: the 429 is raised.
    session = _SequenceSession([(429, {}, {"Retry-After": "600"})])
    with pytest.raises(requests.HTTPError):
        Eurostat(session=session).dataset_json("x")
    assert len(session.calls) == 1


def test_rate_limit_defaults_and_ceiling() -> None:
    """Both clients keep to one request per second and cannot go faster."""
    assert RATE_LIMIT.interval == pytest.approx(1.0)
    assert "no published limit" in RATE_LIMIT.source
    one = pytest.approx(1.0)
    for rate in (None, 0):
        assert Eurostat(requests_per_second=rate).throttle.interval == one
        assert AsyncEurostat(requests_per_second=rate).throttle.interval == one
    slow = AsyncEurostat(requests_per_second=0.25).throttle.interval
    assert Eurostat(requests_per_second=0.5).throttle.interval == pytest.approx(2.0)
    assert slow == pytest.approx(4.0)
    with pytest.raises(http.RateLimitError):
        Eurostat(requests_per_second=2)
    with pytest.raises(http.RateLimitError):
        AsyncEurostat(requests_per_second=1.5)
    # Sync and async clients draw on one budget.
    assert Eurostat().throttle._state is AsyncEurostat().throttle._state
    assert AsyncEurostat().max_concurrency == 1


def test_throttle_spaces_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Back-to-back requests are spaced by the limit's one second."""
    monkeypatch.undo()  # the real shortfall, not the autouse stub
    monkeypatch.setattr(http, "_SHARED", {})
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    es, _ = _client()
    es.data("x")
    es.data("x")
    assert len(sleeps) == 1
    assert 0.9 < sleeps[0] <= 1.0


def test_every_sync_path_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Data, dimensions, frames and update helpers all wait on the throttle."""
    waits = _count_waits(monkeypatch)
    es, session = _client()
    es.data("x")
    es.dimensions("x")
    es.to_dataframe("x")
    es.to_dataframes(["a", "b"])
    assert waits["n"] == len(session.calls) == 5


def test_sync_polls_asynchronous_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ASYNCHRONOUS_RESPONSE is asked again after the poll interval."""
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    waits = _count_waits(monkeypatch)
    session = _SequenceSession(
        [(413, _PENDING, {}), (200, _PENDING, {}), (200, PAYLOAD, {})]
    )
    es = Eurostat(session=session, async_poll_interval=30, async_timeout=60)
    assert es.dataset_json("x") == PAYLOAD
    assert sleeps == [30, 30]
    assert waits["n"] == 3
    # Still pending once the waits would pass the timeout: a clear error.
    session = _SequenceSession([(413, _PENDING, {})])
    es = Eurostat(session=session, async_poll_interval=30, async_timeout=45)
    with pytest.raises(ExtractionPendingError, match="still preparing x after 45"):
        es.dataset_json("x")
    assert len(session.calls) == 2
    # async_timeout=0 raises at once.
    session = _SequenceSession([(413, _PENDING, {})])
    with pytest.raises(ExtractionPendingError):
        Eurostat(session=session, async_timeout=0).dataset_json("x")
    assert len(session.calls) == 1
    # A 413 that is an error, not the warning, is raised as such.
    session = _SequenceSession([(413, {"error": {"status": 413}}, {})])
    with pytest.raises(requests.HTTPError):
        Eurostat(session=session).dataset_json("x")


def test_async_polls_asynchronous_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """The async client polls the same way and frees its slot meanwhile."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        """Record the delay instead of waiting it out."""
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    answers = [httpx.Response(413, json=_PENDING), httpx.Response(200, json=PAYLOAD)]

    def handler(request: httpx.Request) -> httpx.Response:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    async def run(limit: float) -> dict[str, Any]:
        """Fetch one payload."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(
            client=client, async_poll_interval=20, async_timeout=limit
        ) as aes:
            return await aes.dataset_json("x")

    assert asyncio.run(run(20)) == PAYLOAD
    assert sleeps == [20]
    answers[:] = [httpx.Response(413, json=_PENDING)]
    with pytest.raises(ExtractionPendingError):
        asyncio.run(run(10))


def test_bad_poll_settings() -> None:
    """Polling settings are checked by both clients."""
    with pytest.raises(ValueError, match="async_poll_interval"):
        Eurostat(async_poll_interval=0)
    with pytest.raises(ValueError, match="async_timeout"):
        Eurostat(async_timeout=-1)
    with pytest.raises(ValueError, match="async_poll_interval"):
        AsyncEurostat(async_poll_interval=-5)
    with pytest.raises(ValueError, match="async_timeout"):
        AsyncEurostat(async_timeout=-1)


def test_pending_warning_shapes() -> None:
    """Only the ASYNCHRONOUS_RESPONSE warning counts as pending."""
    assert core._pending_warning(_PENDING) is not None
    assert core._pending_warning(None) is None
    assert core._pending_warning({"warning": "x"}) is None
    assert core._pending_warning({"warning": {"label": "OTHER"}}) is None


def test_async_logs_like_sync(caplog: pytest.LogCaptureFixture) -> None:
    """The async client logs the request and summary on the package logger."""

    async def run() -> None:
        """Fetch rows and a frame."""
        async with AsyncEurostat(client=_mock_client()) as aes:
            await aes.data("x")
            await aes.to_dataframe("x")

    with caplog.at_level(logging.DEBUG, logger="eurostat_client"):
        asyncio.run(run())
    assert "GET x" in caplog.text
    assert "HTTP 200 for x" in caplog.text
    assert caplog.text.count("Fetched 2 observations from x") == 2


# --------------------------------------------------------------------------- #
# Low-severity review fixes (2026-11-06)
# --------------------------------------------------------------------------- #
def test_main_bare_labels_flag_keeps_dataset(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A bare ``--labels`` before the dataset does not swallow it."""
    monkeypatch.setattr(Eurostat, "dataset_json", lambda *_a, **_k: PAYLOAD)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "data", "--labels", "x"])
    core.main()
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["geo_label"] == "Germany"


@pytest.mark.parametrize(("filters", "extra"), [({"geo": []}, {}), (None, {"geo": ()})])
def test_empty_filter_list_raises(
    filters: dict[str, Any] | None, extra: dict[str, Any]
) -> None:
    """An empty filter list raises instead of fetching every category."""
    es, session = _client()
    with pytest.raises(ValueError, match="empty filter list for 'geo'"):
        es.data("x", filters, **extra)
    assert session.calls == []


def test_tidy_unknown_time_codes_raise() -> None:
    """Unrecognised time codes raise rather than collapsing into NaT dates."""
    time = {"label": "Time", "category": {"index": {"2020-X1": 0, "2020-X2": 1}}}
    payload = {**PAYLOAD, "dimension": {**PAYLOAD["dimension"], "time": time}}
    es, _ = _client(payload)
    with pytest.raises(ValueError, match="unrecognised time codes 2020-X1, 2020-X2"):
        es.to_dataframe("x", tidy=True)
    # The default shape keeps the codes and still works.
    assert es.to_dataframe("x")["time"].tolist() == ["2020-X1", "2020-X2"]


# --------------------------------------------------------------------------- #
# Comext
# --------------------------------------------------------------------------- #
# A Comext-shaped payload (DS-045409): freq x reporter x partner x product x
# flow x indicators x time, with sizes [1, 1, 3, 1, 1, 2, 2], so
#   flat = partner * 4 + indicator * 2 + month.
# Like the real endpoint, Comext lists EXT_EU27_2020 as a partner category (with
# its label) but sends no value for it. AE has all four cells, QA January only.
COMEXT_PAYLOAD: dict[str, Any] = {
    "id": ["freq", "reporter", "partner", "product", "flow", "indicators", "time"],
    "size": [1, 1, 3, 1, 1, 2, 2],
    "role": {"time": ["time"]},
    "dimension": {
        "freq": {"category": {"index": {"M": 0}, "label": {"M": "Monthly"}}},
        "reporter": {
            "category": {"index": {"EU": 0}, "label": {"EU": "European Union"}}
        },
        "partner": {
            "category": {
                "index": {"AE": 0, "EXT_EU27_2020": 1, "QA": 2},
                "label": {
                    "AE": "United Arab Emirates",
                    "EXT_EU27_2020": "Extra-EU27 (from 2020)",
                    "QA": "Qatar",
                },
            }
        },
        "product": {
            "category": {
                "index": {"27101999": 0},
                "label": {"27101999": "Lubricating oils and other heavy oils"},
            }
        },
        "flow": {"category": {"index": {"1": 0}, "label": {"1": "IMPORT"}}},
        "indicators": {
            "category": {"index": {"VALUE_IN_EUROS": 0, "QUANTITY_IN_100KG": 1}}
        },
        "time": {"category": {"index": {"2025-01": 0, "2025-02": 1}}},
    },
    "value": {"0": 1200, "1": 900, "2": 300, "3": 250, "8": 50, "10": 12},
}

COMEXT_TIDY_COLUMNS = [
    "date",
    "freq",
    "reporter",
    "partner",
    "product",
    "flow",
    "indicators",
    "value",
    "unit",
]


def _comext_client(
    payload: dict[str, Any] | None = None,
) -> tuple[Eurostat, _FakeSession]:
    """Return a Comext client wired to a fake session, and the session."""
    session = _FakeSession(COMEXT_PAYLOAD if payload is None else payload)
    return Eurostat.comext(session=session, timeout=5), session


def test_comext_constructor() -> None:
    """``comext()`` targets the Comext endpoint and keeps the other arguments."""
    assert COMEXT_BASE == (
        "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data"
    )
    es, session = _comext_client()
    assert type(es) is Eurostat
    assert es.base == COMEXT_BASE
    assert es.timeout == 5
    assert es.lang == "en"
    es.dataset_json("DS-045409", COMEXT_FILTERS, sinceTimePeriod="2025-01")
    url, params, _ = session.calls[0]
    assert url == f"{COMEXT_BASE}/DS-045409"
    assert params == {
        "format": "JSON",
        "lang": "en",
        **COMEXT_FILTERS,
        "sinceTimePeriod": "2025-01",
    }
    # Same host: Comext requests draw on the one shared budget.
    assert es.throttle._state is Eurostat().throttle._state

    class _Mine(Eurostat):
        """A subclass, to check ``comext`` builds the class it is called on."""

    assert type(_Mine.comext(lang="de")) is _Mine
    aes = AsyncEurostat.comext(max_concurrency=2)
    assert type(aes) is AsyncEurostat
    assert (aes.base, aes.max_concurrency) == (COMEXT_BASE, 2)
    assert aes.throttle._state is es.throttle._state


def test_comext_dataframes() -> None:
    """Comext rows come out in both shapes; ``indicators`` is a dimension column."""
    es, _ = _comext_client()
    df = es.to_dataframe("DS-045409", COMEXT_FILTERS)
    assert len(df) == 6
    assert set(df["partner"]) == {"AE", "QA"}
    assert set(df["partner_label"]) == {"United Arab Emirates", "Qatar"}
    tidy = es.to_dataframe("DS-045409", COMEXT_FILTERS, tidy=True)
    assert tidy.columns.tolist() == COMEXT_TIDY_COLUMNS
    assert tidy["unit"].isna().all()  # Comext has no unit dimension
    qa = tidy[tidy["partner"] == "QA"]
    assert qa["date"].tolist() == [pd.Timestamp("2025-01-01")] * 2
    assert sorted(qa["value"].tolist()) == [12.0, 50.0]


def test_comext_async() -> None:
    """The async Comext client requests the Comext endpoint too."""
    calls: list[httpx.Request] = []

    async def run() -> pd.DataFrame:
        """Fetch the Comext payload as a tidy frame."""
        client = _mock_client(COMEXT_PAYLOAD, calls)
        async with AsyncEurostat.comext(client=client) as aes:
            return await aes.to_dataframe("DS-045409", COMEXT_FILTERS, tidy=True)

    frame = asyncio.run(run())
    assert str(calls[0].url).startswith(f"{COMEXT_BASE}/DS-045409?")
    assert calls[0].url.params.get_list("partner") == ["AE", "QA"]
    es, _ = _comext_client()
    expected = es.to_dataframe("DS-045409", COMEXT_FILTERS, tidy=True)
    pd.testing.assert_frame_equal(frame, expected)


@pytest.mark.parametrize(
    ("argv", "base"),
    [
        (["--comext", "dimensions", "DS-045409"], COMEXT_BASE),
        (["dimensions", "DS-045409", "--comext"], COMEXT_BASE),
        (["dimensions", "DS-045409"], BASE),
    ],
)
def test_cli_comext_flag(
    argv: list[str],
    base: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A bare ``--comext`` before or after the command switches the endpoint."""
    session = _FakeSession(COMEXT_PAYLOAD)
    monkeypatch.setattr(core, "build_session", lambda: session)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", *argv])
    core.main()
    assert "partner (partner): 3 categories" in capsys.readouterr().out
    url, params, _ = session.calls[0]
    assert url == f"{base}/DS-045409"
    # The flag is consumed by the CLI, not sent to the API as a query key.
    assert params == {"format": "JSON", "lang": "en"}


# --------------------------------------------------------------------------- #
# Empty results keep their columns
# --------------------------------------------------------------------------- #
def test_empty_result_keeps_columns() -> None:
    """A request without observations still gives the frame's columns."""
    es, _ = _client(EMPTY_PAYLOAD)
    assert es.data("x") == []
    df = es.to_dataframe("x")
    assert df.empty
    assert df.columns.tolist() == ["geo", "geo_label", "time", "time_label", "value"]
    assert df["value"].dtype == "float64"
    assert df["value"].sum() == 0
    bare = es.to_dataframe("x", include_labels=False)
    assert bare.columns.tolist() == ["geo", "time", "value"]
    tidy = es.to_dataframe("x", tidy=True)
    assert tidy.empty
    assert tidy.columns.tolist() == ["date", "geo", "value", "unit"]
    assert tidy["date"].dtype == "datetime64[ns]"
    polars_frame = es.to_dataframe("x", as_polars=True)
    assert polars_frame.columns == df.columns.tolist()
    assert polars_frame.height == 0


def test_empty_result_dtypes_match_a_full_one() -> None:
    """The empty frame's code and label columns have the dtypes rows would give."""
    es, session = _client()
    full = es.to_dataframe("x")
    session.payload = {**PAYLOAD, "value": {}, "status": {}}
    empty = es.to_dataframe("x")
    assert empty.columns.tolist() == full.columns.drop("flag").tolist()
    for col in ("geo", "geo_label", "time", "time_label"):
        assert empty[col].dtype == full[col].dtype
    # Stacking an empty pull onto a full one keeps the full one's dtypes.
    stacked = pd.concat([empty, full], ignore_index=True)
    assert stacked["geo"].dtype == full["geo"].dtype


def test_empty_comext_result_keeps_columns() -> None:
    """A Comext request that matches nothing keeps every dimension column."""
    es, _ = _comext_client({**COMEXT_PAYLOAD, "value": {}})
    df = es.to_dataframe("DS-045409", include_labels=False)
    assert df.columns.tolist() == [*COMEXT_PAYLOAD["id"], "value"]
    assert es.to_dataframe("DS-045409", tidy=True).columns.tolist() == (
        COMEXT_TIDY_COLUMNS
    )


def test_empty_result_async_matches_sync() -> None:
    """The async client returns the same empty frame."""
    es, _ = _client(EMPTY_PAYLOAD)

    async def run() -> pd.DataFrame:
        """Fetch the empty payload."""
        async with AsyncEurostat(client=_mock_client(EMPTY_PAYLOAD)) as aes:
            return await aes.to_dataframe("x")

    pd.testing.assert_frame_equal(asyncio.run(run()), es.to_dataframe("x"))


# --------------------------------------------------------------------------- #
# Requested codes without observations
# --------------------------------------------------------------------------- #
def test_missing_code_listed_without_values_warns() -> None:
    """A code Comext lists but has no value for is named; other rows are kept."""
    es, _ = _comext_client()
    filters = {**COMEXT_FILTERS, "partner": ["AE", "QA", "EXT_EU27_2020"]}
    with pytest.warns(MissingCodesWarning) as record:
        df = es.to_dataframe("DS-045409", filters)
    assert len(record) == 1
    message = str(record[0].message)
    assert message.startswith(
        "DS-045409: no observations for partner EXT_EU27_2020. Each is either not "
        "a code of this dataset or has no data for this request"
    )
    # The warning points at the caller's line, not inside the package.
    assert record[0].filename == __file__
    assert len(df) == 6
    assert set(df["partner"]) == {"AE", "QA"}


def test_missing_code_dropped_from_categories_warns() -> None:
    """A code the dissemination API drops from the categories is named too."""
    es, _ = _client()
    with pytest.warns(MissingCodesWarning, match=r"for geo ZZ, XX; time 2030\."):
        rows = es.data(
            "x", {"geo": ["DE", "ZZ", "FR", "XX"], "time": ["2020", "2021", "2030"]}
        )
    assert len(rows) == 2


def test_missing_codes_empty_result() -> None:
    """When nothing matches, the warning says so and lists every code sent."""
    payload = {
        **COMEXT_PAYLOAD,
        "dimension": {
            **COMEXT_PAYLOAD["dimension"],
            "product": {"category": {"index": {"27100059": 0}}},
        },
        "value": {},
    }
    es, _ = _comext_client(payload)
    filters = {"partner": ["AE", "QA"], "product": "27100059"}
    with pytest.warns(MissingCodesWarning) as record:
        df = es.to_dataframe("DS-045409", filters)
    assert str(record[0].message) == (
        "DS-045409: the request matched no observations (partner AE, QA; product "
        "27100059). A code may not belong to this dataset, or this combination "
        "has no data for the requested period."
    )
    assert df.empty
    assert df["value"].tolist() == []


def test_missing_codes_ignores_case_numbers_and_other_params() -> None:
    """Codes and dimension names match case-insensitively; numbers are codes."""
    es, _ = _client()
    es.data("x", {"GEO": ["de", "fr"]}, sinceTimePeriod="2030", lang="de")
    comext, _ = _comext_client()
    comext.data("DS-045409", {"flow": 1, "partner": ("ae", "qa")})


def test_missing_codes_list_values_with_nulls() -> None:
    """A list-valued payload counts only non-null cells as observations."""
    es, session = _client({**PAYLOAD, "value": [1, None, None, 4], "status": None})
    es.data("x", {"geo": ["DE", "FR"]})
    session.payload = {**PAYLOAD, "value": [1, 2, None, None], "status": None}
    with pytest.warns(MissingCodesWarning, match="for geo FR"):
        es.data("x", {"geo": ["DE", "FR"]})


def test_missing_codes_message_is_capped() -> None:
    """A long list of codes is cut after ten, with a count of the rest."""
    codes = [f"Z{i:02d}" for i in range(13)]
    message = core._missing_message("x", {"geo": codes}, empty=False)
    assert "geo Z00, Z01, Z02, Z03, Z04, Z05, Z06, Z07, Z08, Z09 and 3 more." in message


def test_missing_codes_can_be_an_error() -> None:
    """The usual warnings filter turns the warning into an exception."""
    es, _ = _client()
    with warnings.catch_warnings():
        warnings.simplefilter("error", MissingCodesWarning)
        with pytest.raises(MissingCodesWarning, match="geo ZZ"):
            es.data("x", {"geo": "ZZ"})
        warnings.simplefilter("ignore", MissingCodesWarning)
        assert es.data("x", {"geo": "ZZ"}) == es.data("x")


def test_missing_codes_async_warns() -> None:
    """The async client checks the codes the same way."""

    async def run() -> list[dict[str, Any]]:
        """Fetch rows with one code that has no data."""
        async with AsyncEurostat(client=_mock_client()) as aes:
            return await aes.data("x", {"geo": ["DE", "ZZ"]})

    with pytest.warns(MissingCodesWarning, match="x: no observations for geo ZZ"):
        rows = asyncio.run(run())
    assert len(rows) == 2


@pytest.mark.filterwarnings("default::eurostat_client.MissingCodesWarning")
def test_cli_logs_missing_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """On the command line the warning is a log line on stderr and in the file."""
    log_file = tmp_path / "run.log"
    session = _FakeSession(COMEXT_PAYLOAD)
    monkeypatch.setattr(core, "build_session", lambda: session)
    argv = ["--comext", "--log-file", str(log_file), "data", "DS-045409"]
    argv += ["--partner", "[AE,EXT_EU27_2020]", "--labels=False"]
    monkeypatch.setattr(sys, "argv", ["eurostat-client", *argv])
    core.main()
    out, err = capsys.readouterr()
    assert len(json.loads(out)) == 6  # the fake serves every row
    assert "no observations for partner EXT_EU27_2020" in err
    assert "fire" not in err  # not Python's "file:line: Warning" quoting Fire
    text = log_file.read_text(encoding="utf-8")
    assert "WARNING - DS-045409: no observations for partner EXT_EU27_2020" in text


def test_cli_missing_codes_as_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Under ``-W error`` (here pytest's own filter) it is a one-line error."""
    monkeypatch.setattr(core, "build_session", _FakeSession)
    monkeypatch.setattr(sys, "argv", ["eurostat-client", "raw", "x", "--geo", "ZZ"])
    with pytest.raises(SystemExit) as info:
        core.main()
    assert info.value.code == 1
    assert capsys.readouterr().err.startswith("Error: x: no observations for geo ZZ.")


def test_cli_showwarning_passes_other_warnings_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Warnings other than MissingCodesWarning reach Python's own printer."""
    shown: list[tuple[Any, ...]] = []
    monkeypatch.setattr(core, "_SHOW_WARNING", lambda *args: shown.append(args))
    core._cli_showwarning("old", DeprecationWarning, "f.py", 3)
    assert shown == [("old", DeprecationWarning, "f.py", 3, None, None)]
