"""This module tests :mod:`eurostat_client.missing_codes`: the MissingCodesWarning."""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running the async client
import warnings  # For turning the warning into an error
from typing import Any  # For type hints

import pytest  # For warns and raises

from eurostat_client import (
    AsyncEurostat,  # For the async client
    MissingCodesWarning,  # For the expected warning
    missing_codes,  # For the missing-codes helpers
)
from fakes import (
    COMEXT_FILTERS,  # For the Comext filters
    COMEXT_PAYLOAD,  # For the Comext answer
    PAYLOAD,  # For the dataset answer
    comext_client,  # For a Comext client on the fake API
    make_client,  # For a client on the fake API
    mock_client,  # For an async client on a mock transport
)


def test_missing_code_listed_without_values_warns() -> None:
    """This function checks that a code Comext lists but has no value for is named; other rows are kept."""
    es, _ = comext_client()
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
    """This function checks that a code the dissemination API drops from the categories is named too."""
    es, _ = make_client()
    with pytest.warns(MissingCodesWarning, match=r"for geo ZZ, XX; time 2030\."):
        rows = es.data(
            "x", {"geo": ["DE", "ZZ", "FR", "XX"], "time": ["2020", "2021", "2030"]}
        )
    assert len(rows) == 2


def test_missing_codes_empty_result() -> None:
    """This function checks that when nothing matches, the warning says so and lists every code sent."""
    payload = {
        **COMEXT_PAYLOAD,
        "dimension": {
            **COMEXT_PAYLOAD["dimension"],
            "product": {"category": {"index": {"27100059": 0}}},
        },
        "value": {},
    }
    es, _ = comext_client(payload)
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
    """This function checks that codes and dimension names match case-insensitively; numbers are codes."""
    es, _ = make_client()
    es.data("x", {"GEO": ["de", "fr"]}, sinceTimePeriod="2030", lang="de")
    comext, _ = comext_client()
    comext.data("DS-045409", {"flow": 1, "partner": ("ae", "qa")})


def test_missing_codes_list_values_with_nulls() -> None:
    """This function checks that a list-valued payload counts only non-null cells as observations."""
    es, session = make_client({**PAYLOAD, "value": [1, None, None, 4], "status": None})
    es.data("x", {"geo": ["DE", "FR"]})
    session.payload = {**PAYLOAD, "value": [1, 2, None, None], "status": None}
    with pytest.warns(MissingCodesWarning, match="for geo FR"):
        es.data("x", {"geo": ["DE", "FR"]})


def test_missing_codes_message_is_capped() -> None:
    """This function checks that a long list of codes is cut after ten, with a count of the rest."""
    codes = [f"Z{i:02d}" for i in range(13)]
    message = missing_codes._missing_message("x", {"geo": codes}, empty=False)
    assert "geo Z00, Z01, Z02, Z03, Z04, Z05, Z06, Z07, Z08, Z09 and 3 more." in message


def test_missing_codes_can_be_an_error() -> None:
    """This function checks that the usual warnings filter turns the warning into an exception."""
    es, _ = make_client()
    with warnings.catch_warnings():
        warnings.simplefilter("error", MissingCodesWarning)
        with pytest.raises(MissingCodesWarning, match="geo ZZ"):
            es.data("x", {"geo": "ZZ"})
        warnings.simplefilter("ignore", MissingCodesWarning)
        assert es.data("x", {"geo": "ZZ"}) == es.data("x")


def test_missing_codes_async_warns() -> None:
    """This function checks that the async client checks the codes the same way."""

    async def run() -> list[dict[str, Any]]:
        """This function fetches rows with one code that has no data."""
        async with AsyncEurostat(client=mock_client()) as aes:
            return await aes.data("x", {"geo": ["DE", "ZZ"]})

    with pytest.warns(MissingCodesWarning, match="x: no observations for geo ZZ"):
        rows = asyncio.run(run())
    assert len(rows) == 2
