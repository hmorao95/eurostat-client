"""
This module provides synthetic JSON-stat payloads and fake HTTP sessions for the tests.

:class:`FakeSession` serves a tiny synthetic JSON-stat payload, so every code
path below :meth:`Eurostat.dataset_json` runs for real; :func:`mock_client`
does the same for the async client over ``httpx``. The payloads are made up in
Eurostat's layout.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from typing import TYPE_CHECKING, Any  # For type hints

import httpx  # For mock async transports and responses
import requests  # For the fake session and response types

from eurostat_client import (
    BASE,  # For the API base URL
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
