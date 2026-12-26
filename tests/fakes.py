"""
This module provides synthetic JSON-stat payloads and fake HTTP sessions for the tests.

:class:`FakeSession` serves a tiny synthetic JSON-stat payload, so every code
path below :meth:`Eurostat.dataset_json` runs for real; :func:`mock_client`
does the same for the async client over ``httpx``. :func:`through_both` makes one
call through both clients and checks that they agree. The payloads are made up
in Eurostat's layout.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running the async client
import json  # For the bodies of the adapter's answers
from collections.abc import (
    AsyncIterator,  # For telling the async iterator from a coroutine
    Iterator,  # For telling the sync iterator from a result
)
from typing import TYPE_CHECKING, Any  # For type hints

import httpx  # For mock async transports and responses
import pandas as pd  # For comparing DataFrames
import polars as pl  # For comparing polars frames
import requests  # For the fake session and response types
from requests.adapters import BaseAdapter  # For answering by URL

from eurostat_client import (
    BASE,  # For the API base URL
    AsyncEurostat,  # For the async client the calls are compared with
    Eurostat,  # For the client the fakes build
)
from eurostat_client import cli as es_cli  # For the CLI facade

if TYPE_CHECKING:
    from collections.abc import Callable  # For the handler type

    import pytest  # For the monkeypatch type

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


PENDING = {
    "warning": {
        "status": 413,
        "label": "ASYNCHRONOUS_RESPONSE. Your request will be treated "
        "asynchronously. Please try again later.",
    }
}


class FakeResponse(requests.Response):
    """This class is a :class:`requests.Response` that serves a canned JSON payload."""

    def __init__(self, payload: dict[str, Any], status: int = 200) -> None:
        """This method stores the payload to return and the HTTP status."""
        super().__init__()
        self._payload = payload
        self.status_code = status
        self.reason = "Client Error"
        self.url = BASE

    def json(self, **kwargs: Any) -> dict[str, Any]:
        """This method returns the canned payload."""
        return self._payload


class FakeSession(requests.Session):
    """This class is a session whose ``get`` records the call and returns a canned response."""

    def __init__(
        self, payload: dict[str, Any] | None = None, status: int = 200
    ) -> None:
        """This method stores the response to serve and starts an empty call log."""
        super().__init__()
        self.payload = PAYLOAD if payload is None else payload
        self.status = status
        self.calls: list[tuple[str, dict[str, Any], float]] = []

    def get(self, url: str | bytes, **kwargs: Any) -> requests.Response:
        """This method records the request and returns the canned response."""
        self.calls.append((str(url), kwargs["params"], kwargs["timeout"]))
        return FakeResponse(self.payload, self.status)


class SequenceSession(FakeSession):
    """This class is a fake session that serves a list of ``(status, payload, headers)``."""

    def __init__(
        self, answers: list[tuple[int, dict[str, Any], dict[str, str]]]
    ) -> None:
        """This method stores the answers, served in order (the last one repeats)."""
        super().__init__()
        self.answers = answers

    def get(self, url: str | bytes, **kwargs: Any) -> requests.Response:
        """This method records the request and serves the next answer."""
        self.calls.append((str(url), kwargs["params"], kwargs["timeout"]))
        status, payload, headers = self.answers[
            min(len(self.calls), len(self.answers)) - 1
        ]
        resp = FakeResponse(payload, status)
        resp.headers.update(headers)
        return resp


def make_client(
    payload: dict[str, Any] | None = None, status: int = 200
) -> tuple[Eurostat, FakeSession]:
    """This function returns a client wired to a fake session, and the session."""
    session = FakeSession(payload, status)
    return Eurostat(base=BASE + "/", session=session, timeout=5, lang="fr"), session


def serve_cli(
    monkeypatch: pytest.MonkeyPatch, session: Callable[[], requests.Session]
) -> None:
    """
    This function makes the clients the CLI builds send through a fake session.

    Args:
        monkeypatch (pytest.MonkeyPatch): Replaces ``Eurostat`` in the CLI.
        session (Callable[[], requests.Session]): Returns the session each
            new client uses.
    """

    class _Faked(Eurostat):
        """This class is ``Eurostat`` with a fake session unless one is given."""

        def __init__(self, *args: Any, **kwargs: Any) -> None:
            """This method builds the client on ``session()``."""
            kwargs.setdefault("session", session())
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(es_cli, "Eurostat", _Faked)


def make_cli() -> tuple[es_cli._Cli, FakeSession]:
    """This function returns a CLI facade wired to a fake session, and the session."""
    cli = es_cli._Cli()
    cli._es, session = make_client()
    return cli, session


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


def revised(payload: dict[str, Any]) -> dict[str, Any]:
    """This function returns a copy of ``payload`` with one value revised and one added."""
    values = dict(payload["value"])
    values["0"] = 1.6  # revised (PCH, DE, Q1)
    values["2"] = 3  # new (PCH, FR, Q1)
    values.pop("4")  # (I15, DE, Q1) no longer in the pull: kept as history
    return {**payload, "value": values}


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


def mock_client(
    payload: dict[str, Any] | None = None,
    calls: list[httpx.Request] | None = None,
) -> httpx.AsyncClient:
    """This function returns an ``httpx.AsyncClient`` that serves ``payload`` for any request."""
    body = PAYLOAD if payload is None else payload

    def handler(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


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


def comext_client(
    payload: dict[str, Any] | None = None,
) -> tuple[Eurostat, FakeSession]:
    """This function returns a Comext client wired to a fake session, and the session."""
    session = FakeSession(COMEXT_PAYLOAD if payload is None else payload)
    return Eurostat.comext(session=session, timeout=5), session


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


# The made-up countries of ``countries``, with one value each.
COUNTRY_VALUES = {"DE": 10, "ES": 20, "FR": 30}


def countries(url: httpx.URL) -> tuple[int, object]:
    """
    This function answers a query as Eurostat does: the countries asked for, all without a filter.

    An unknown code is dropped without an error. The countries come in the
    order asked for, and each period asked for is one time category.
    """
    asked = url.params.get_list("geo")
    found = [c for c in asked or COUNTRY_VALUES if c in COUNTRY_VALUES]
    times = [v for k, v in url.params.multi_items() if k.lower() == "time"] or ["2024"]
    return 200, {
        "id": ["geo", "time"],
        "size": [len(found), len(times)],
        "dimension": {
            "geo": {"category": {"index": {c: i for i, c in enumerate(found)}}},
            "time": {"category": {"index": {t: i for i, t in enumerate(times)}}},
        },
        "value": [COUNTRY_VALUES[c] for c in found for _ in times],
    }


def body_bytes(body: object) -> bytes:
    """This function returns an answer's bytes: JSON, or ``body`` itself if it is bytes already."""
    return body if isinstance(body, bytes) else json.dumps(body).encode()


class UrlAdapter(BaseAdapter):
    """This class is a ``requests`` adapter that answers each URL with a function's status and body."""

    def __init__(self, answer: Callable[[httpx.URL], tuple[int, object]]) -> None:
        """This method stores the function and starts an empty list of the URLs asked for."""
        super().__init__()
        self.answer = answer
        self.urls: list[httpx.URL] = []

    def send(self, request: requests.PreparedRequest, **_: Any) -> requests.Response:  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        """This method answers a request without a connection."""
        self.urls.append(httpx.URL(str(request.url)))
        status, body = self.answer(self.urls[-1])
        resp = requests.Response()
        resp.status_code = status
        resp.reason = httpx.codes.get_reason_phrase(status)
        resp.url = str(request.url)
        resp.request = request
        resp._content = body_bytes(body)
        return resp

    def close(self) -> None:
        """This method has nothing to close."""


def url_client(
    answer: Callable[[httpx.URL], tuple[int, object]] = countries, **kwargs: Any
) -> tuple[Eurostat, UrlAdapter]:
    """This function returns a sync client whose URLs ``answer`` serves, and the adapter that keeps them."""
    adapter = UrlAdapter(answer)
    session = requests.Session()
    session.mount("https://", adapter)
    return Eurostat(session=session, **kwargs), adapter


def _outcome(call: Callable[[], object]) -> object:
    """This function returns what a call gives, or the error it raises."""
    try:
        return call()
    except (ValueError, requests.HTTPError, httpx.HTTPStatusError) as exc:
        return exc


def _assert_same(one: object, other: object) -> None:
    """This function checks that two results, frames and mappings of frames included, are equal."""
    if isinstance(one, dict) and isinstance(other, dict):
        assert list(one) == list(other)
        for key, value in one.items():
            _assert_same(value, other[key])
    elif isinstance(one, pd.DataFrame) and isinstance(other, pd.DataFrame):
        pd.testing.assert_frame_equal(one, other)
    elif isinstance(one, pl.DataFrame) and isinstance(other, pl.DataFrame):
        assert one.equals(other)
    elif isinstance(one, ValueError):
        assert (type(one), str(one)) == (type(other), str(other))
    elif not isinstance(one, Exception):
        assert one == other


def through_both(
    call: Callable[[Any], Any],
    answer: Callable[[httpx.URL], tuple[int, object]] = countries,
) -> tuple[Any, Any, list[list[tuple[str, str]]]]:
    """
    This function makes one call through the sync and the async client and checks that they agree.

    Both send through the library's own encoding of the query to the same
    made-up server. They must send the same queries and give the same result
    or ``ValueError``; the HTTP errors of the two libraries are left to the
    caller to compare.

    Args:
        call (Callable[[Any], Any]): Calls a method of the client it is given.
        answer (Callable[[httpx.URL], tuple[int, object]]): The server.

    Returns:
        tuple[Any, Any, list[list[tuple[str, str]]]]: The sync outcome, the
        async outcome (a result or the error) and the queries sent.
    """
    urls: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(request.url)
        status, body = answer(request.url)
        return httpx.Response(status, content=body_bytes(body))

    async def run() -> object:
        """This function makes the call on an async client."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(client=client) as aes, client:
            result = call(aes)
            if isinstance(result, AsyncIterator):
                return [row async for row in result]
            return await result

    def plain() -> object:
        result = call(es)
        return list(result) if isinstance(result, Iterator) else result

    es, adapter = url_client(answer)
    one = _outcome(plain)
    other = _outcome(lambda: asyncio.run(run()))
    _assert_same(one, other)
    queries = [url.params.multi_items() for url in adapter.urls]
    assert queries == [url.params.multi_items() for url in urls]
    return one, other, queries
