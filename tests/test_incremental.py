"""This module tests :mod:`eurostat_client.incremental`: Parquet, update_csv and new_observations."""

from __future__ import annotations  # For postponed evaluation of annotations

import logging  # For log levels
from pathlib import Path  # For the temporary output paths
from typing import Any  # For type hints

import pandas as pd  # For building and reading back DataFrames
import pytest  # For parametrising and log capture
from wrapkit.incremental import SchemaChangeError  # For the shape-change error

from eurostat_client import incremental  # For the incremental helpers
from fakes import (
    EMPTY_PAYLOAD,  # For an empty answer
    PAYLOAD_UNITS,  # For the answer with units
    TIDY_COLUMNS,  # For the expected tidy columns
    make_client,  # For a client on the fake API
    revised,  # For an answer with revised values
)


def test_to_parquet_round_trip(tmp_path: Path) -> None:
    """This function checks that the Parquet file reads back equal to the frame, in both shapes."""
    # Numeric values, no flags: pandas versions disagree on how a partly missing
    # object column (``flag``) reads back (None or NaN), which is not ours to test.
    numeric = {**PAYLOAD_UNITS, "value": {"0": 1.5, "1": 2.0, "4": 100.0}, "status": {}}
    es, _ = make_client(numeric)
    for tidy in (False, True):
        path = es.to_parquet(tmp_path / f"x{tidy}.parquet", "x", tidy=tidy)
        assert path.exists()
        pd.testing.assert_frame_equal(
            pd.read_parquet(path), es.to_dataframe("x", tidy=tidy)
        )


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_cycle(tmp_path: Path, shape: str) -> None:
    """This function checks that first run writes all, a rerun is a no-op, a revision is upserted."""
    tidy = shape == "tidy"
    es, session = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    first = es.update_csv(path, "x", tidy=tidy)
    assert len(first) == 5
    written = path.read_text("utf-8")

    # Idempotent: the CSV round trip does not make rows look new or revised.
    assert es.update_csv(path, "x", tidy=tidy).empty
    assert path.read_text("utf-8") == written

    session.payload = revised(PAYLOAD_UNITS)
    changed = es.update_csv(str(path), "x", tidy=tidy)
    assert sorted(changed["value"].tolist()) == [1.6, 3.0]
    stored = pd.read_csv(path)
    assert len(stored) == 6  # 5 old + 1 new; the dropped row is kept
    assert 100.0 in stored["value"].tolist()
    assert 1.5 not in stored["value"].tolist()
    assert es.update_csv(path, "x", tidy=tidy).empty


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_zero_byte_file_is_a_first_run(tmp_path: Path, shape: str) -> None:
    """This function checks that a zero-byte stored CSV counts as no prior extract instead of raising."""
    tidy = shape == "tidy"
    es, _ = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    path.write_bytes(b"")
    assert len(es.new_observations(path, "x", tidy=tidy)) == 5
    assert len(es.update_csv(path, "x", tidy=tidy)) == 5
    assert len(pd.read_csv(path)) == 5
    assert es.update_csv(path, "x", tidy=tidy).empty


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_empty_pull_leaves_file_untouched(
    tmp_path: Path, shape: str
) -> None:
    """This function checks that an empty fresh pull reports no new rows and leaves the CSV as it is."""
    tidy = shape == "tidy"
    es, session = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", tidy=tidy)
    written = path.read_text("utf-8")
    session.payload = EMPTY_PAYLOAD
    assert es.update_csv(path, "x", tidy=tidy).empty
    assert es.new_observations(path, "x", tidy=tidy).empty
    assert path.read_text("utf-8") == written


@pytest.mark.parametrize("shape", ["default", "tidy"])
def test_update_csv_empty_first_pull_writes_nothing(tmp_path: Path, shape: str) -> None:
    """This function checks that an empty first pull writes no file, so the next real pull is a first run."""
    tidy = shape == "tidy"
    es, session = make_client(EMPTY_PAYLOAD)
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
    """This function checks that a stored CSV without columns (only a blank line) counts as no extract."""
    tidy = shape == "tidy"
    es, _ = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    path.write_text("\n", "utf-8")
    assert len(es.new_observations(path, "x", tidy=tidy)) == 5
    assert len(es.update_csv(path, "x", tidy=tidy)) == 5
    assert len(pd.read_csv(path)) == 5
    assert es.update_csv(path, "x", tidy=tidy).empty


def test_update_csv_flag_revision(tmp_path: Path) -> None:
    """This function checks that a changed status flag alone counts as a revision."""
    es, session = make_client(PAYLOAD_UNITS)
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
    """This function checks that each outcome is logged at INFO."""
    es, session = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    with caplog.at_level(logging.INFO, logger="eurostat_client"):
        es.update_csv(path, "x")
        es.update_csv(path, "x")
        session.payload = revised(PAYLOAD_UNITS)
        es.update_csv(path, "x")
    text = caplog.text
    assert "with 5 rows" in text
    assert "is already up to date" in text
    assert "Upserted 2 new/revised rows" in text
    assert "(6 rows total)" in text


def test_new_observations(tmp_path: Path) -> None:
    """This function checks that only rows missing from the extract (and, optionally, revisions) return."""
    es, session = make_client(PAYLOAD_UNITS)
    existing = es.to_dataframe("x", tidy=True)
    session.payload = revised(PAYLOAD_UNITS)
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
    """This function checks that codes that look numeric or like NA survive the CSV round trip."""
    payload = {
        "id": ["geo", "time"],
        "size": [2, 1],
        "dimension": {
            "geo": {"category": {"index": {"NA": 0, "01": 1}}},
            "time": {"category": {"index": {"2020": 0}}},
        },
        "value": [1, 2],
    }
    es, _ = make_client(payload)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", include_labels=False)
    prior = incremental._read_existing(path, es.to_dataframe("x", include_labels=False))
    # The file is sorted by key; the codes stay text and keep their values.
    assert dict(zip(prior["geo"], prior["value"], strict=True)) == {"NA": 1, "01": 2}
    assert es.update_csv(path, "x", include_labels=False).empty


def test_select_new_other_shape_is_all_new() -> None:
    """This function checks that a prior extract without the key columns makes every row new."""
    fresh = pd.DataFrame({"geo": ["DE"], "value": [1.0]})
    other = pd.DataFrame({"country": ["DE"], "value": [1.0]})
    assert len(incremental._select_new(fresh, other, ["geo"])) == 1


def test_update_csv_flags_appearing_are_revisions(tmp_path: Path) -> None:
    """This function checks that a flag column first appearing is merged, not refused."""
    es, session = make_client({**PAYLOAD_UNITS, "status": {}})
    path = tmp_path / "x.csv"
    es.update_csv(path, "x")
    assert "flag" not in pd.read_csv(path).columns
    session.payload = PAYLOAD_UNITS
    changed = es.update_csv(path, "x")
    assert changed["geo"].tolist() == ["DE"]
    assert pd.read_csv(path)["flag"].notna().sum() == 1


def test_update_csv_refuses_another_shape(tmp_path: Path) -> None:
    """This function checks that switching labels or the tidy shape raises instead of mixing rows."""
    es, _ = make_client(PAYLOAD_UNITS)
    path = tmp_path / "x.csv"
    es.update_csv(path, "x")
    written = path.read_bytes()
    with pytest.raises(SchemaChangeError, match="lack"):
        es.update_csv(path, "x", include_labels=False)
    with pytest.raises(SchemaChangeError):
        es.update_csv(path, "x", tidy=True)
    assert path.read_bytes() == written


def _monthly(
    series: list[str], values: dict[str, list[int]], flag: str = "", dim: str = "s_adj"
) -> dict[str, Any]:
    """
    This function builds a made-up monthly answer for Germany, 2024-01 onwards.

    Args:
        series (list[str]): The codes of the dimension ``dim``; none leaves the
            dimension out.
        values (dict[str, list[int]]): The months with one value per series.
        flag (str): The status of the last month; empty for no ``status`` block.
        dim (str): The name of the dimension.

    Returns:
        dict[str, Any]: The JSON-stat payload.
    """
    months = list(values)
    dims = {"geo": ["DE"], **({dim: series} if series else {}), "time": months}
    cells = [values[m][i] for i in range(len(series) or 1) for m in months]
    last = {i for i in range(len(cells)) if (i + 1) % len(months) == 0}
    return {
        "id": list(dims),
        "size": [len(codes) for codes in dims.values()],
        "dimension": {
            name: {
                "category": {
                    "index": {c: i for i, c in enumerate(codes)},
                    "label": {c: f"label of {c}" for c in codes},
                }
            }
            for name, codes in dims.items()
        },
        "value": cells,
        **({"status": {str(i): flag for i in last}} if flag else {}),
    }


DEFAULT: dict[str, bool] = {}
NO_LABELS = {"include_labels": False}
TIDY = {"tidy": True}

# The stored months (no flag) and those of the next run, one of them new.
OLD = {"2024-01": [1, 11], "2024-02": [2, 12]}
NEXT = {"2024-02": [2, 12], "2024-03": [3, 13]}


@pytest.mark.parametrize("flag", ["", "p"])
@pytest.mark.parametrize(
    ("before", "after", "answer"),
    [
        (DEFAULT, NO_LABELS, (["CA", "SCA"], NEXT)),
        (NO_LABELS, DEFAULT, (["CA", "SCA"], NEXT)),
        (DEFAULT, TIDY, (["CA", "SCA"], NEXT)),
        (NO_LABELS, TIDY, (["CA", "SCA"], NEXT)),
        (TIDY, DEFAULT, (["CA", "SCA"], NEXT)),
        (TIDY, NO_LABELS, (["CA", "SCA"], NEXT)),
        # The answer lacks a dimension of the file, names it differently ...
        (DEFAULT, DEFAULT, ([], NEXT)),
        (NO_LABELS, NO_LABELS, ([], NEXT)),
        (TIDY, TIDY, ([], NEXT)),
        (NO_LABELS, NO_LABELS, (["CA", "SCA"], NEXT, "adjust")),
        (TIDY, TIDY, (["CA", "SCA"], NEXT, "adjust")),
    ],
)
def test_update_csv_refuses_another_shape_with_a_first_flag(
    before: dict[str, bool],
    after: dict[str, bool],
    answer: tuple[Any, ...],
    flag: str,
    tmp_path: Path,
) -> None:
    """This function checks that a file of another shape is refused, also when the run brings the first flag."""
    series, values, *dim = answer
    es, session = make_client(_monthly(["CA", "SCA"], OLD))
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", None, **before)
    written = path.read_bytes()
    session.payload = _monthly(series, values, flag, *dim)
    for update in (es.update_csv, es.update_extract):
        with pytest.raises(SchemaChangeError, match="lacks") as info:
            update(path, "x", None, **after)
        assert str(path) in str(info.value)
        assert path.read_bytes() == written


@pytest.mark.parametrize("flag", ["", "p"])
def test_update_csv_refuses_a_new_dimension(flag: str, tmp_path: Path) -> None:
    """This function checks that rows are not stored twice when Eurostat adds a dimension to the dataset."""
    es, session = make_client(_monthly([], OLD))
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", include_labels=False)
    written = path.read_bytes()
    session.payload = _monthly(["CA"], NEXT, flag)
    with pytest.raises(SchemaChangeError, match=r"adds \['s_adj'\]"):
        es.update_csv(path, "x", include_labels=False)
    assert path.read_bytes() == written


def test_update_csv_refuses_a_file_without_values(tmp_path: Path) -> None:
    """This function checks that a table that is no extract (it has no ``value``) is not merged into."""
    es, _ = make_client(_monthly([], NEXT, "p"))
    path = tmp_path / "x.csv"
    path.write_text("geo,time\nDE,2024-01\n", "utf-8")
    with pytest.raises(SchemaChangeError, match=r"adds \['value'\]"):
        es.update_csv(path, "x", include_labels=False)
    assert path.read_text("utf-8") == "geo,time\nDE,2024-01\n"


@pytest.mark.parametrize("shape", [DEFAULT, NO_LABELS, TIDY])
def test_update_csv_goes_on_when_the_first_flag_appears(
    shape: dict[str, bool], tmp_path: Path
) -> None:
    """This function checks a scheduled update: no flag, then a first one, then none again."""
    es, session = make_client(_monthly(["CA", "SCA"], OLD))
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", None, **shape)
    session.payload = _monthly(["CA", "SCA"], NEXT, "p")
    changed = es.update_csv(path, "x", None, **shape)
    assert sorted(changed["value"]) == [3, 13]
    stored = pd.read_csv(path)
    assert sorted(stored["value"]) == [1, 2, 3, 11, 12, 13]
    assert (
        not stored.drop(columns=["flag", "unit"], errors="ignore")
        .isna()
        .to_numpy()
        .any()
    )
    if shape is TIDY:
        assert "flag" not in stored  # the tidy shape drops the flags
        return
    assert stored.loc[stored["flag"] == "p", "time"].tolist() == ["2024-03"] * 2
    assert es.update_csv(path, "x", None, **shape).empty
    session.payload = _monthly(["CA", "SCA"], NEXT)
    assert sorted(es.update_csv(path, "x", None, **shape)["value"]) == [3, 13]
    assert pd.read_csv(path)["flag"].isna().all()


def _with_unit(payload: dict[str, Any]) -> dict[str, Any]:
    """This function returns the answer with a ``unit`` dimension of one code."""
    unit = {"unit": {"category": {"index": {"EUR": 0}}}}
    return {
        **payload,
        "id": ["unit", *payload["id"]],
        "size": [1, *payload["size"]],
        "dimension": {**unit, **payload["dimension"]},
    }


@pytest.mark.parametrize("units", ["appear", "go"])
def test_update_csv_refuses_a_tidy_file_with_or_without_units(
    units: str, tmp_path: Path
) -> None:
    """This function checks the tidy ``unit`` column, there also for a dataset without units."""
    old, new = _monthly([], OLD), _monthly([], NEXT, "p")
    es, session = make_client(old if units == "appear" else _with_unit(old))
    path = tmp_path / "x.csv"
    es.update_csv(path, "x", tidy=True)
    written = path.read_bytes()
    session.payload = _with_unit(new) if units == "appear" else new
    with pytest.raises(SchemaChangeError, match=r"without a code in \['unit'\]"):
        es.update_csv(path, "x", tidy=True)
    assert path.read_bytes() == written


@pytest.mark.parametrize("series", [["CA", "SCA"], []])
def test_update_csv_refuses_a_file_an_earlier_version_mixed(
    series: list[str], tmp_path: Path
) -> None:
    """This function checks that a file with rows of two shapes is not continued."""
    path = tmp_path / "x.csv"
    mixed = "geo,s_adj,time,value,flag\nDE,SCA,2024-01,11,\nDE,,2024-02,2,p\n"
    path.write_text(mixed, "utf-8")
    es, _ = make_client(_monthly(series, NEXT, "p"))
    with pytest.raises(SchemaChangeError, match="delete the file and fetch it again"):
        es.update_csv(path, "x", include_labels=False)
    assert path.read_text("utf-8") == mixed
