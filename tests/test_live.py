"""This module runs live tests against the real Eurostat API (run with ``pytest -m live``)."""

from __future__ import annotations  # For postponed evaluation of annotations

import pandas as pd  # For the expected period
import pytest  # For the live marker and warns

from eurostat_client import (
    Eurostat,  # For the live client
    MissingCodesWarning,  # For the expected warning
)
from fakes import COMEXT_FILTERS  # For the Comext filters


@pytest.mark.live
def test_live_small_request() -> None:
    """This function checks that the real API returns tidy rows for a tightly filtered request."""
    rows = Eurostat().data(
        "iww_go_qnave",
        {"geo": "DE", "freq": "Q", "unit": "THS_T"},
        sinceTimePeriod="2023",
    )
    assert rows
    assert rows[0]["geo"] == "DE"


@pytest.mark.live
def test_live_comext_cn8() -> None:
    """This function checks that Comext serves EU monthly CN8 imports; a code without data is warned about."""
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
