"""This module tests :mod:`eurostat_client.jsonstat`: unpacking, tidy and polars output."""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running the async client
import sys  # For hiding polars from the import system

import pandas as pd  # For checking the tidy columns and dtypes
import polars as pl  # For the polars frame type
import pytest  # For parametrising, monkeypatching and raises

from eurostat_client import (
    AsyncEurostat,  # For the async client
    jsonstat,  # For the JSON-stat helpers
)
from fakes import (
    COMEXT_PAYLOAD,  # For the Comext answer
    COMEXT_TIDY_COLUMNS,  # For the expected Comext tidy columns
    EMPTY_PAYLOAD,  # For an empty answer
    PAYLOAD,  # For the dataset answer
    PAYLOAD_UNITS,  # For the answer with units
    TIDY_COLUMNS,  # For the expected tidy columns
    comext_client,  # For a Comext client on the fake API
    make_client,  # For a client on the fake API
    mock_client,  # For an async client on a mock transport
)


def test_unravel_decodes_dimensions() -> None:
    """This function checks that flat indices map back to each dimension's code and label, with flags."""
    rows = list(jsonstat._tidy(PAYLOAD, include_labels=True))
    assert len(rows) == 2
    by = {(r["geo"], r["time"]): r for r in rows}
    assert by["DE", "2020"]["value"] == 10
    assert by["DE", "2020"]["geo_label"] == "Germany"
    assert by["DE", "2020"]["time_label"] == "2020"  # falls back to the code
    assert "flag" not in by["DE", "2020"]
    assert by["FR", "2021"]["value"] == 40
    assert by["FR", "2021"]["flag"] == "p"


def test_include_labels_false() -> None:
    """This function checks that labels are omitted on request."""
    rows = list(jsonstat._tidy(PAYLOAD, include_labels=False))
    assert "geo_label" not in rows[0]
    assert set(rows[0]) >= {"geo", "time", "value"}


def test_list_values_skip_nulls() -> None:
    """This function checks that a list-valued ``value`` is decoded and ``None`` cells are skipped."""
    payload = {**PAYLOAD, "value": [1, None, None, 4], "status": None}
    rows = list(jsonstat._tidy(payload, include_labels=False))
    assert [(r["geo"], r["time"], r["value"]) for r in rows] == [
        ("DE", "2020", 1),
        ("FR", "2021", 4),
    ]


def test_tidy_columns_dtypes_and_order() -> None:
    """This function checks that ``tidy=True`` gives date, dimensions, value, unit with the shared dtypes."""
    es, _ = make_client(PAYLOAD_UNITS)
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
    """This function checks that a dataset without a ``unit`` dimension gets ``<NA>`` units."""
    es, _ = make_client()
    df = es.to_dataframe("x", tidy=True, include_labels=True)
    assert df.columns.tolist() == ["date", "geo", "value", "unit"]
    assert df["unit"].isna().all()
    assert df["date"].tolist() == [
        pd.Timestamp("2020-01-01"),
        pd.Timestamp("2021-01-01"),
    ]


def test_default_shape_unchanged() -> None:
    """This function checks that without ``tidy`` the frame keeps codes, labels and flags as before."""
    es, _ = make_client(PAYLOAD_UNITS)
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
    """This function checks that every Eurostat time code maps to the start of its period."""
    assert jsonstat._period_start(code) == pd.Timestamp(expected).to_pydatetime()


@pytest.mark.parametrize("code", ["2022-13", "2022-W60", "total", ""])
def test_period_start_unknown(code: str) -> None:
    """This function checks that unparsable or impossible codes give no date."""
    assert jsonstat._period_start(code) is None


def test_snake_and_time_dim() -> None:
    """This function checks that dimension ids are snake-cased; the time role falls back to ``time``."""
    assert jsonstat._snake("nace_r2") == "nace_r2"
    assert jsonstat._snake("RegioS") == "regio_s"
    assert jsonstat._time_dim({"role": {"time": ["TIME_PERIOD"]}}) == "TIME_PERIOD"
    assert jsonstat._time_dim({}) == "time"


def test_as_polars() -> None:
    """This function checks that ``as_polars=True`` returns a polars frame with the same columns."""
    es, _ = make_client(PAYLOAD_UNITS)
    out = es.to_dataframe("x", tidy=True, as_polars=True)
    assert isinstance(out, pl.DataFrame)
    assert out.columns == TIDY_COLUMNS
    assert out.height == 5
    es, _ = make_client()
    default = es.to_dataframe("x", as_polars=True)
    assert isinstance(default, pl.DataFrame)
    assert "geo_label" in default.columns


def test_as_polars_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that without polars the error names the extra to install."""
    monkeypatch.setitem(sys.modules, "polars", None)
    es, _ = make_client()
    with pytest.raises(ImportError, match=r'pip install "eurostat-client\[polars\]"'):
        es.to_dataframe("x", as_polars=True)


def test_tidy_unknown_time_codes_raise() -> None:
    """This function checks that unrecognised time codes raise rather than collapsing into NaT dates."""
    time = {"label": "Time", "category": {"index": {"2020-X1": 0, "2020-X2": 1}}}
    payload = {**PAYLOAD, "dimension": {**PAYLOAD["dimension"], "time": time}}
    es, _ = make_client(payload)
    with pytest.raises(ValueError, match="unrecognised time codes 2020-X1, 2020-X2"):
        es.to_dataframe("x", tidy=True)
    # The default shape keeps the codes and still works.
    assert es.to_dataframe("x")["time"].tolist() == ["2020-X1", "2020-X2"]


def test_empty_result_keeps_columns() -> None:
    """This function checks that a request without observations still gives the frame's columns."""
    es, _ = make_client(EMPTY_PAYLOAD)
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
    """This function checks that the empty frame's code and label columns have the dtypes rows would give."""
    es, session = make_client()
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
    """This function checks that a Comext request that matches nothing keeps every dimension column."""
    es, _ = comext_client({**COMEXT_PAYLOAD, "value": {}})
    df = es.to_dataframe("DS-045409", include_labels=False)
    assert df.columns.tolist() == [*COMEXT_PAYLOAD["id"], "value"]
    assert es.to_dataframe("DS-045409", tidy=True).columns.tolist() == (
        COMEXT_TIDY_COLUMNS
    )


def test_empty_result_async_matches_sync() -> None:
    """This function checks that the async client returns the same empty frame."""
    es, _ = make_client(EMPTY_PAYLOAD)

    async def run() -> pd.DataFrame:
        """This function fetches the empty payload."""
        async with AsyncEurostat(client=mock_client(EMPTY_PAYLOAD)) as aes:
            return await aes.to_dataframe("x")

    pd.testing.assert_frame_equal(asyncio.run(run()), es.to_dataframe("x"))
