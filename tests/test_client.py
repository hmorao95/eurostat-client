"""This module tests :mod:`eurostat_client.client`: the sync and async clients, with faked HTTP."""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For running the async client
import datetime as dt  # For dates as period bounds
import logging  # For log levels
import time  # For the real clock and sleeps the tests patch
from itertools import product  # For every pair of a parameter and a value
from operator import methodcaller  # For one call made on both clients
from typing import TYPE_CHECKING, Any  # For type hints

import httpx  # For mock async transports and responses
import numpy as np  # For arrays of codes
import pandas as pd  # For comparing DataFrames
import polars as pl  # For the polars frame type
import pytest  # For fixtures, monkeypatching and raises
import requests  # For responses and HTTP errors
from requests.adapters import HTTPAdapter  # For the session's retry adapter
from wrapkit import http  # For the throttles and retry policy

from eurostat_client import (
    BASE,  # For the dissemination API base URL
    COMEXT_BASE,  # For the Comext base URL
    RATE_LIMIT,  # For the rate limit
    AsyncEurostat,  # For the async client
    Eurostat,  # For the sync client
    ExtractionPendingError,  # For the not-yet-ready extraction error
    build_session,  # For the session builder
)
from eurostat_client import client as es_client  # For the module's private constants
from fakes import (
    COMEXT_FILTERS,  # For the Comext filters
    COMEXT_PAYLOAD,  # For the Comext answer
    COMEXT_TIDY_COLUMNS,  # For the expected Comext tidy columns
    PAYLOAD,  # For the dataset answer
    PAYLOAD_UNITS,  # For the answer with units
    PENDING,  # For the pending-extraction answer
    SequenceSession,  # For a session that replays answers
    body_bytes,  # For the bytes an answer comes as
    comext_client,  # For a Comext client on the fake API
    make_client,  # For a client on the fake API
    mock_client,  # For an async client on a mock transport
    through_both,  # For one call through both clients
    url_client,  # For a client whose real URLs are answered
)

if TYPE_CHECKING:
    from collections.abc import (
        Callable,  # For the handler type
        Iterator,  # For the order a set is read in
    )
    from pathlib import Path  # For the files and the snapshot folder


def test_client_base_and_session() -> None:
    """This function checks that the default client targets the data endpoint; retries are wrapkit's."""
    es = Eurostat()
    assert es.base.endswith("/data")
    assert es.lang == "en"
    session = build_session()
    assert "eurostat-client" in str(session.headers["User-Agent"])
    # The session itself does not retry: get_with_retries does, throttled.
    adapter = session.get_adapter("https://example.org")
    assert isinstance(adapter, HTTPAdapter)
    assert adapter.max_retries.total == 0
    assert es_client._RETRY_POLICY.max_retries == 5


def test_dataset_json_builds_request() -> None:
    """This function checks that filters and extra parameters are merged into the query string."""
    es, session = make_client()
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
    """This function checks that HTTP errors propagate as :class:`requests.HTTPError`."""
    es, _ = make_client(status=400)
    with pytest.raises(requests.HTTPError):
        es.dataset_json("nope")


# An error answer in Eurostat's layout.
REFUSAL = {
    "status": 400,
    "id": 150,
    "label": 'INVALID_QUERY_DIMENSION:  Dimension "TYPO"\n is not defined',
}
REASON = 'INVALID_QUERY_DIMENSION: Dimension "TYPO" is not defined'


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"error": [REFUSAL]}, REASON),
        ({"error": [REFUSAL, {"label": "a second one"}]}, REASON),
        ({"error": REFUSAL}, REASON),
        ({"error": []}, None),
        ({"error": [{"status": 400}]}, None),
        ({"error": [{"label": None}]}, None),
        ({"error": "Bad Request"}, None),
        ({}, None),
        ([], None),
        (None, None),
        (b"<html>Bad Request</html>", None),
    ],
)
def test_http_error_gives_eurostats_reason(body: object, reason: str | None) -> None:
    """This function checks that both clients' error names what Eurostat says is wrong, when it says so."""
    sync, other, _ = through_both(
        lambda es: es.data("x", typo="X"), lambda _: (400, body)
    )
    assert type(sync) is requests.HTTPError
    assert type(other) is httpx.HTTPStatusError
    for error, start in (
        (sync, "400 Client Error: Bad Request for url: https://"),
        (other, "Client error '400 Bad Request' for url 'https://"),
    ):
        first = str(error).splitlines()[0]
        assert first.startswith(start)
        assert error.response.status_code == 400
        assert error.response.content == body_bytes(body)
        if reason is None:
            assert "Eurostat" not in str(error)
        else:
            assert first.endswith(f" - Eurostat's reason: {reason}")


def test_data_and_iter_data() -> None:
    """This function checks that ``data`` returns the tidy rows that ``iter_data`` yields."""
    es, _ = make_client()
    rows = es.data("x", include_labels=False)
    assert rows == list(es.iter_data("x", include_labels=False))
    assert rows[0] == {"geo": "DE", "time": "2020", "value": 10}


def test_dimensions_orders_categories() -> None:
    """This function checks that categories come back in index order with labels (or codes)."""
    es, _ = make_client()
    dims = es.dimensions("x")
    assert list(dims) == ["geo", "time"]
    assert dims["geo"] == {
        "label": "Geo",
        "categories": {"DE": "Germany", "FR": "France"},
    }
    assert dims["time"]["categories"] == {"2020": "2020", "2021": "2021"}


def test_to_dataframe() -> None:
    """This function checks that ``to_dataframe`` wraps the tidy rows in a DataFrame."""
    es, _ = make_client()
    df = es.to_dataframe("x")
    assert isinstance(df, pd.DataFrame)
    assert df.shape == (2, 6)
    assert df["value"].tolist() == [10, 40]


def test_request_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that each request and its HTTP status are logged at DEBUG."""
    es, _ = make_client()
    with caplog.at_level(logging.DEBUG, logger="eurostat_client"):
        es.dataset_json("iww_go_qnave", {"geo": "DE"})
    assert "GET iww_go_qnave" in caplog.text
    assert "'geo': 'DE'" in caplog.text
    assert "HTTP 200 for iww_go_qnave" in caplog.text


def test_data_logs_summary(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that a fetch reports the number of observations at INFO."""
    es, _ = make_client()
    with caplog.at_level(logging.INFO, logger="eurostat_client"):
        es.data("iww_go_qnave")
    assert "Fetched 2 observations from iww_go_qnave" in caplog.text


def test_to_dataframes_sync() -> None:
    """This function checks that ``to_dataframes`` fetches each dataset with its own filters."""
    es, session = make_client()
    frames = es.to_dataframes({"a": {"geo": "DE"}, "b": None}, tidy=True)
    assert list(frames) == ["a", "b"]
    assert frames["a"].columns.tolist() == ["date", "geo", "value", "unit"]
    assert session.calls[0][1]["geo"] == "DE"
    assert "geo" not in session.calls[1][1]
    polars_frames = es.to_dataframes(["a"], as_polars=True)
    assert isinstance(polars_frames["a"], pl.DataFrame)


def test_async_matches_sync() -> None:
    """This function checks that every async read method returns exactly what the sync client returns."""
    es, _ = make_client(PAYLOAD_UNITS)
    calls: list[httpx.Request] = []

    async def run() -> None:
        """This function compares each async method with its sync twin."""
        client = mock_client(PAYLOAD_UNITS, calls)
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
    """This function checks that ``to_dataframes`` overlaps requests but never exceeds ``max_concurrency``."""
    state = {"now": 0, "peak": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        """This function serves the payload slowly, tracking how many requests overlap."""
        state["now"] += 1
        state["peak"] = max(state["peak"], state["now"])
        await asyncio.sleep(0.01)
        state["now"] -= 1
        return httpx.Response(200, json=PAYLOAD)

    async def run() -> dict[str, pd.DataFrame]:
        """This function fetches six datasets at once."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(client=client, max_concurrency=2) as aes:
            return await aes.to_dataframes([f"d{i}" for i in range(6)], tidy=True)

    frames = asyncio.run(run())
    assert list(frames) == [f"d{i}" for i in range(6)]
    assert state["peak"] == 2
    es, _ = make_client()
    pd.testing.assert_frame_equal(frames["d0"], es.to_dataframe("x", tidy=True))


def test_async_to_dataframes_polars() -> None:
    """This function checks that ``as_polars`` works for the concurrent bulk fetch too."""

    async def run() -> dict[str, pl.DataFrame]:
        """This function fetches one dataset as polars."""
        async with AsyncEurostat(client=mock_client()) as aes:
            return await aes.to_dataframes({"a": {"geo": "DE"}}, as_polars=True)

    assert isinstance(asyncio.run(run())["a"], pl.DataFrame)


def test_async_client_lifecycle() -> None:
    """This function checks that an owned client is created with the object and closed; a caller's is left open."""

    async def run() -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
        """This function opens and closes an owned and a caller-supplied client."""
        owned = AsyncEurostat()
        client = owned.session
        assert owned.session is client
        assert owned.user_agent == es_client._USER_AGENT
        await owned.aclose()
        assert client.is_closed
        await owned.aclose()  # closing twice is harmless
        mine = mock_client()
        async with AsyncEurostat(client=mine):
            pass
        return client, mine

    owned_client, caller_client = asyncio.run(run())
    assert owned_client.is_closed
    assert not caller_client.is_closed


class _HeaderSession(SequenceSession):
    """This class is a fake session that also records the headers of each request."""

    def __init__(self) -> None:
        """This method serves the default payload; starts an empty header log."""
        super().__init__([(200, PAYLOAD, {})])
        self.sent: list[object] = []

    def get(self, url: str | bytes, **kwargs: Any) -> requests.Response:
        """This method records the request's headers, then serves the payload."""
        self.sent.append(kwargs.get("headers"))
        return super().get(url, **kwargs)


def test_user_agent_on_a_callers_session() -> None:
    """This function checks that a caller's User-Agent is kept; requests' own is replaced by the package's."""
    stock = _HeaderSession()
    Eurostat(session=stock).dataset_json("x")
    custom = _HeaderSession()
    custom.headers["User-Agent"] = "someone-else/1.0"
    Eurostat(session=custom).dataset_json("x")
    built = _HeaderSession()
    built.headers.update(build_session("mine/2.0").headers)
    Eurostat(session=built).dataset_json("x")
    assert stock.sent == [{"User-Agent": es_client._USER_AGENT}]
    assert custom.sent == [None]
    assert built.sent == [None]


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"User-Agent": "someone-else/1.0"}, "someone-else/1.0"),
        ({}, es_client._USER_AGENT),
    ],
)
def test_async_user_agent_on_a_callers_client(
    headers: dict[str, str], expected: str
) -> None:
    """This function checks that a caller's client keeps its User-Agent; httpx's own is replaced."""
    calls: list[httpx.Request] = []
    client = mock_client(calls=calls)
    client.headers.update(headers)

    async def run() -> None:
        """This function fetches once through the caller's client."""
        async with AsyncEurostat(client=client) as aes:
            await aes.dataset_json("x")
        await client.aclose()

    asyncio.run(run())
    assert calls[0].headers["User-Agent"] == expected


def test_async_user_agent_argument() -> None:
    """This function checks that ``user_agent`` is sent by the client the object creates."""
    aes = AsyncEurostat(user_agent="custom-agent/3.0")
    assert aes.user_agent == "custom-agent/3.0"
    asyncio.run(aes.aclose())


def test_repr() -> None:
    """This function checks that the repr names the endpoint, the language and the timeout."""
    assert repr(Eurostat(lang="fr", timeout=5)) == (
        f"Eurostat(base={BASE!r}, lang='fr', timeout=5)"
    )
    aes = AsyncEurostat.comext()
    assert repr(aes) == f"AsyncEurostat(base={COMEXT_BASE!r}, lang='en', timeout=90)"
    asyncio.run(aes.aclose())


def test_base_can_be_reassigned() -> None:
    """This function checks that assigning ``base`` sends later requests to the new endpoint."""
    es, session = make_client()
    es.base = COMEXT_BASE
    es.dataset_json("x")
    assert es.base == es.base_url == COMEXT_BASE
    assert session.calls[0][0] == f"{COMEXT_BASE}/x"


def test_own_session_is_closed() -> None:
    """This function checks that a session the client made is closed with it; a caller's is not."""
    with Eurostat() as es:
        closed: list[bool] = []
        es.session.close = lambda: closed.append(True)  # type: ignore[method-assign]
    assert closed == [True]
    session = SequenceSession([(200, PAYLOAD, {})])
    session_closed: list[bool] = []
    session.close = lambda: session_closed.append(True)  # type: ignore[method-assign]
    with Eurostat(session=session):
        pass
    assert session_closed == []


def test_async_rejects_bad_concurrency() -> None:
    """This function checks that ``max_concurrency`` must be positive."""
    with pytest.raises(ValueError, match="max_concurrency"):
        AsyncEurostat(max_concurrency=0)


def test_async_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that 429/5xx and transport errors are retried, then the last error surfaces."""
    sleeps: list[float] = []

    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        """This function records the delay instead of waiting it out."""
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
        """This function fetches one payload through a client backed by ``handler``."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(client=client) as aes:
            return await aes.dataset_json("x")

    turns = {"n": 0}
    real_turn = http.AsyncThrottle.await_turn

    async def counted(self: http.AsyncThrottle) -> None:
        """This function counts every wait on the throttle."""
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
    """This function counts calls to the sync throttle's ``wait``; returns the live counter."""
    waits = {"n": 0}
    real_wait = http.Throttle.wait

    def counted(self: http.Throttle) -> None:
        """This function counts, then waits as usual."""
        waits["n"] += 1
        real_wait(self)

    monkeypatch.setattr(http.Throttle, "wait", counted)
    return waits


def test_sync_retries_are_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that sync retries wait on the throttle and honour ``Retry-After`` in full."""
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(http, "_jitter", lambda: 1.0)
    waits = _count_waits(monkeypatch)
    session = SequenceSession(
        [(503, {}, {}), (429, {}, {"Retry-After": "90"}), (200, PAYLOAD, {})]
    )
    es = Eurostat(session=session)
    assert es.dataset_json("x") == PAYLOAD
    assert sleeps == [0.8, 90.0]
    assert waits["n"] == 3
    # A Retry-After beyond two minutes is not retried: the 429 is raised.
    session = SequenceSession([(429, {}, {"Retry-After": "600"})])
    with pytest.raises(requests.HTTPError):
        Eurostat(session=session).dataset_json("x")
    assert len(session.calls) == 1


def test_rate_limit_defaults_and_ceiling() -> None:
    """This function checks that both clients keep to one request per second and cannot go faster."""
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
    """This function checks that back-to-back requests are spaced by the limit's one second."""
    monkeypatch.undo()  # the real shortfall, not the autouse stub
    monkeypatch.setattr(http, "_SHARED", {})
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    es, _ = make_client()
    es.data("x")
    es.data("x")
    assert len(sleeps) == 1
    assert 0.9 < sleeps[0] <= 1.0


def test_every_sync_path_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that data, dimensions, frames and update helpers all wait on the throttle."""
    waits = _count_waits(monkeypatch)
    es, session = make_client()
    es.data("x")
    es.dimensions("x")
    es.to_dataframe("x")
    es.to_dataframes(["a", "b"])
    assert waits["n"] == len(session.calls) == 5


def test_sync_polls_asynchronous_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that an ASYNCHRONOUS_RESPONSE is asked again after the poll interval."""
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    waits = _count_waits(monkeypatch)
    session = SequenceSession(
        [(413, PENDING, {}), (200, PENDING, {}), (200, PAYLOAD, {})]
    )
    es = Eurostat(session=session, async_poll_interval=30, async_timeout=60)
    assert es.dataset_json("x") == PAYLOAD
    assert sleeps == [30, 30]
    assert waits["n"] == 3
    # Still pending once the waits would pass the timeout: a clear error.
    session = SequenceSession([(413, PENDING, {})])
    es = Eurostat(session=session, async_poll_interval=30, async_timeout=45)
    with pytest.raises(ExtractionPendingError, match="still preparing x after 45"):
        es.dataset_json("x")
    assert len(session.calls) == 2
    # async_timeout=0 raises at once.
    session = SequenceSession([(413, PENDING, {})])
    with pytest.raises(ExtractionPendingError):
        Eurostat(session=session, async_timeout=0).dataset_json("x")
    assert len(session.calls) == 1
    # A 413 that is an error, not the warning, is raised as such.
    session = SequenceSession([(413, {"error": {"status": 413}}, {})])
    with pytest.raises(requests.HTTPError):
        Eurostat(session=session).dataset_json("x")


def test_async_polls_asynchronous_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """This function checks that the async client polls the same way and frees its slot meanwhile."""
    sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_sleep(delay: float) -> None:
        """This function records the delay instead of waiting it out."""
        sleeps.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    answers = [httpx.Response(413, json=PENDING), httpx.Response(200, json=PAYLOAD)]

    def handler(request: httpx.Request) -> httpx.Response:
        return answers.pop(0) if len(answers) > 1 else answers[0]

    async def run(limit: float) -> dict[str, Any]:
        """This function fetches one payload."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        async with AsyncEurostat(
            client=client, async_poll_interval=20, async_timeout=limit
        ) as aes:
            return await aes.dataset_json("x")

    assert asyncio.run(run(20)) == PAYLOAD
    assert sleeps == [20]
    answers[:] = [httpx.Response(413, json=PENDING)]
    with pytest.raises(ExtractionPendingError):
        asyncio.run(run(10))


def test_bad_poll_settings() -> None:
    """This function checks that polling settings are checked by both clients."""
    with pytest.raises(ValueError, match="async_poll_interval"):
        Eurostat(async_poll_interval=0)
    with pytest.raises(ValueError, match="async_timeout"):
        Eurostat(async_timeout=-1)
    with pytest.raises(ValueError, match="async_poll_interval"):
        AsyncEurostat(async_poll_interval=-5)
    with pytest.raises(ValueError, match="async_timeout"):
        AsyncEurostat(async_timeout=-1)


def test_pending_warning_shapes() -> None:
    """This function checks that only the ASYNCHRONOUS_RESPONSE warning counts as pending."""
    assert es_client._pending_warning(PENDING) is not None
    assert es_client._pending_warning(None) is None
    assert es_client._pending_warning({"warning": "x"}) is None
    assert es_client._pending_warning({"warning": {"label": "OTHER"}}) is None


def test_async_logs_like_sync(caplog: pytest.LogCaptureFixture) -> None:
    """This function checks that the async client logs the request and summary on the package logger."""

    async def run() -> None:
        """This function fetches rows and a frame."""
        async with AsyncEurostat(client=mock_client()) as aes:
            await aes.data("x")
            await aes.to_dataframe("x")

    with caplog.at_level(logging.DEBUG, logger="eurostat_client"):
        asyncio.run(run())
    assert "GET x" in caplog.text
    assert "HTTP 200 for x" in caplog.text
    assert caplog.text.count("Fetched 2 observations from x") == 2


@pytest.mark.parametrize(("filters", "extra"), [({"geo": []}, {}), (None, {"geo": ()})])
def test_empty_filter_list_raises(
    filters: dict[str, Any] | None, extra: dict[str, Any]
) -> None:
    """This function checks that an empty filter list raises instead of fetching every category."""
    es, session = make_client()
    with pytest.raises(ValueError, match="empty filter list for 'geo'"):
        es.data("x", filters, **extra)
    assert session.calls == []


def test_comext_constructor() -> None:
    """This function checks that ``comext()`` targets the Comext endpoint and keeps the other arguments."""
    assert COMEXT_BASE == (
        "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data"
    )
    es, session = comext_client()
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
        """This class is a subclass, to check ``comext`` builds the class it is called on."""

    assert type(_Mine.comext(lang="de")) is _Mine
    aes = AsyncEurostat.comext(max_concurrency=2)
    assert type(aes) is AsyncEurostat
    assert (aes.base, aes.max_concurrency) == (COMEXT_BASE, 2)
    assert aes.throttle._state is es.throttle._state


def test_comext_dataframes() -> None:
    """This function checks that Comext rows come out in both shapes; ``indicators`` is a dimension column."""
    es, _ = comext_client()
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
    """This function checks that the async Comext client requests the Comext endpoint too."""
    calls: list[httpx.Request] = []

    async def run() -> pd.DataFrame:
        """This function fetches the Comext payload as a tidy frame."""
        client = mock_client(COMEXT_PAYLOAD, calls)
        async with AsyncEurostat.comext(client=client) as aes:
            return await aes.to_dataframe("DS-045409", COMEXT_FILTERS, tidy=True)

    frame = asyncio.run(run())
    assert str(calls[0].url).startswith(f"{COMEXT_BASE}/DS-045409?")
    assert calls[0].url.params.get_list("partner") == ["AE", "QA"]
    es, _ = comext_client()
    expected = es.to_dataframe("DS-045409", COMEXT_FILTERS, tidy=True)
    pd.testing.assert_frame_equal(frame, expected)


# Ways to give several codes.
COLLECTIONS: dict[str, Callable[[list[str]], object]] = {
    "list": list,
    "tuple": tuple,
    "set": set,
    "frozenset": frozenset,
    "dictionary": dict.fromkeys,
    "dictionary keys": lambda codes: dict.fromkeys(codes).keys(),
    "generator": iter,
    "numpy array": np.array,
    "pandas column": lambda codes: pd.Series(codes, dtype=object),
    "unique values": lambda codes: pd.Series(codes, dtype="str").unique(),
    "pandas index": pd.Index,
    "pandas categories": pd.Categorical,
    "polars column": lambda codes: pl.Series(codes, dtype=pl.String),
}

# The read methods both clients have, each with ``geo`` as given.
READS: dict[str, Callable[[Any, object], object]] = {
    "dataset_json": lambda es, geo: es.dataset_json("x", {"geo": geo}),
    "iter_data": lambda es, geo: es.iter_data("x", {"geo": geo}),
    "data": lambda es, geo: es.data("x", {"geo": geo}),
    "data, as a keyword": lambda es, geo: es.data("x", geo=geo),
    "dimensions": lambda es, geo: es.dimensions("x", {"geo": geo}),
    "to_dataframe": lambda es, geo: es.to_dataframe("x", {"geo": geo}),
    "tidy": lambda es, geo: es.to_dataframe("x", {"geo": geo}, tidy=True),
    "polars": lambda es, geo: es.to_dataframe("x", {"geo": geo}, as_polars=True),
    "to_dataframes": lambda es, geo: es.to_dataframes({"a": {"geo": geo}, "b": None}),
    "to_dataframes, for every dataset": lambda es, geo: es.to_dataframes(
        ["a", "b"], geo=geo
    ),
}


def _reading(
    read: str, collect: Callable[[list[str]], object], codes: list[str]
) -> Callable[[Any], Any]:
    """This function returns a call of ``read`` that collects the codes anew for each client."""
    return lambda es: READS[read](es, collect(codes))


@pytest.mark.parametrize("read", READS)
def test_codes_in_any_collection(read: str) -> None:
    """This function checks that every collection of codes does what the list does, in both clients."""
    codes = ["DE", "FR"]
    want, _, as_list = through_both(_reading(read, list, codes))
    assert [v for k, v in as_list[0] if k == "geo"] == codes
    for form, collect in COLLECTIONS.items():
        got, _, sent = through_both(_reading(read, collect, codes))
        assert sent == as_list, form
        assert str(got) == str(want), form


@pytest.mark.parametrize("form", COLLECTIONS)
def test_codes_in_any_collection_in_the_writers(form: str, tmp_path: Path) -> None:
    """This function checks the methods only the sync client has the same way."""

    def codes() -> dict[str, object]:
        return {"geo": COLLECTIONS[form](["DE", "FR"])}

    es, adapter = url_client()
    path = tmp_path / "x.csv"
    assert es.update_csv(path, "x", codes())["geo"].tolist() == ["DE", "FR"]
    result = es.update_extract(path, "x", codes())
    assert result is not None
    assert (result.rows, result.written) == (2, False)
    assert es.new_observations(path, "x", codes()).empty
    parquet = es.to_parquet(tmp_path / "x.parquet", "x", codes())
    assert pd.read_parquet(parquet)["geo"].tolist() == ["DE", "FR"]
    assert [u.params.get_list("geo") for u in adapter.urls] == [["DE", "FR"]] * 4


@pytest.mark.parametrize("read", READS)
def test_empty_collection_raises(read: str) -> None:
    """This function checks that no collection without codes turns into a request for every country."""
    for form, collect in COLLECTIONS.items():
        error, _, sent = through_both(_reading(read, collect, []))
        assert isinstance(error, ValueError), form
        assert "empty filter list for 'geo'" in str(error)
        assert sent == [], form


@pytest.mark.parametrize(
    "codes",
    [
        ["DE", None],
        [None],
        ("DE", float("nan")),
        pd.Series(["DE", None], dtype=object),
        pd.Series(["DE", None], dtype="str"),
        pd.array(["DE", None], dtype="string"),
        np.array(["DE", np.nan], dtype=object),
        pd.Series([1, None]),
    ],
)
def test_missing_value_among_codes_raises(codes: object) -> None:
    """This function checks that a missing value among the codes is refused, not sent or left out."""
    error, _, sent = through_both(lambda es: es.data("x", {"geo": codes}))
    assert isinstance(error, ValueError)
    assert "missing value for 'geo'" in str(error)
    assert sent == []


def test_repeated_codes_of_a_column_are_sent_once() -> None:
    """This function checks that a panel's country column asks for each country once, in its order."""
    column = pd.Series(["FR", "DE", "FR", "DE", "DE"])
    _, _, sent = through_both(lambda es: es.data("x", {"geo": column}))
    assert [v for k, v in sent[0] if k == "geo"] == ["FR", "DE"]


def test_numbers_in_a_collection() -> None:
    """This function checks that codes that are numbers are sent as their digits."""
    for codes in (range(2020, 2022), np.array([2020, 2021]), {2021, 2020}):
        _, _, sent = through_both(methodcaller("data", "x", time=codes))
        assert [v for k, v in sent[0] if k == "time"] == ["2020", "2021"]


def test_array_of_one_value_is_one_code() -> None:
    """This function checks that an array without a dimension counts as the code it holds."""
    rows, _, sent = through_both(lambda es: es.data("x", {"geo": np.array("DE")}))
    assert ("geo", "DE") in sent[0]
    assert len(rows) == 1


def test_none_is_not_sent() -> None:
    """This function checks that a parameter set to ``None`` is left out by both clients."""
    _, _, sent = through_both(
        lambda es: es.data("x", {"geo": "DE"}, sinceTimePeriod=None)
    )
    assert [k for k, _ in sent[0]] == ["format", "lang", "geo"]


class _InOrder(set[str]):
    """This class is a set that is read in a given order, as another Python process may read it."""

    def __init__(self, codes: list[str]) -> None:
        """This method stores the codes and their order."""
        super().__init__(codes)
        self.order = codes

    def __iter__(self) -> Iterator[str]:
        """This method reads the codes in the given order."""
        return iter(self.order)


def test_order_of_a_set_does_not_matter() -> None:
    """This function checks that the query and the rows are the same however a set is read."""
    for order in (["DE", "ES", "FR"], ["FR", "ES", "DE"]):
        rows, _, sent = through_both(
            methodcaller("data", "x", {"geo": _InOrder(order)})
        )
        assert [v for k, v in sent[0] if k == "geo"] == ["DE", "ES", "FR"]
        assert [r["geo"] for r in rows] == ["DE", "ES", "FR"]
        frames, _, _ = through_both(methodcaller("to_dataframes", _InOrder(order)))
        assert list(frames) == ["DE", "ES", "FR"]


def test_snapshot_with_a_set_replays(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """This function checks that an answer recorded with a set of codes is found again by both clients."""
    monkeypatch.setenv("WRAPKIT_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "record")
    es, _ = url_client()
    recorded = es.data("x", {"geo": _InOrder(["DE", "FR"])})
    monkeypatch.setenv("WRAPKIT_SNAPSHOT", "replay")
    rows, _, sent = through_both(
        lambda es: es.data("x", {"geo": _InOrder(["FR", "DE"])})
    )
    assert rows == recorded
    assert sent == []


@pytest.mark.parametrize("codes", [["DE", "FR"], ("DE", "FR"), "DE", 2020])
def test_plain_codes_are_passed_on_as_given(codes: object) -> None:
    """This function checks that lists and tuples keep the form snapshots were recorded under."""
    es, session = make_client()
    es.dataset_json("x", {"freq": codes})
    assert session.calls[0][1]["freq"] == codes
    assert type(session.calls[0][1]["freq"]) is type(codes)


PERIOD_NAMES = ["sinceTimePeriod", "untilTimePeriod", "time", "TIME"]


@pytest.mark.parametrize(
    "period",
    [
        2024,
        "2024",
        "2024-S2",
        "2024-Q3",
        "2024Q3",
        "2024-03",
        "2024M03",
        "202403",
        202403,
        "2024-W05",
        "2024-W53",
        "2024-03-15",
        "2024-02-30",
        dt.date(2024, 3, 15),
        "2024-03-15:2024-04-15",
        "2024-03-15 2024-04-15",
        "anything else",
    ],
)
def test_eurostats_period_forms_are_sent_as_they_are(period: object) -> None:
    """This function checks that a period is left alone, and so is what only Eurostat can judge."""
    bounds = dict.fromkeys(PERIOD_NAMES, period)
    _, _, sent = through_both(lambda es: es.dataset_json("x", **bounds))
    assert sent[0][2:] == [(name, str(period)) for name in PERIOD_NAMES]
    # The very object: a snapshot recorded with it is found again.
    assert es_client._query("en", None, bounds)["time"] is period


@pytest.mark.parametrize(
    "day",
    [
        dt.date(2026, 11, 13),
        dt.datetime(2026, 11, 13, 23, 30),  # ruff: ignore[call-datetime-without-tzinfo] - a naive time
        pd.Timestamp("2026-11-13 23:30", tz="Europe/Lisbon"),
        np.datetime64("2026-11-13T23:30:00", "ns"),
        "2026-11-13T23:30:00Z",
        "2026-11-13 23:30",
        " 2026-11-13 ",
        "20261113",
        20261113,
        "2026/11/13",
        "2026.11.13",
        "13/11/2026",
        "11/13/2026",
        "13.11.2026",
        "13-11-2026 08:00",
    ],
)
def test_a_day_with_one_reading_is_sent_in_iso_form(day: object) -> None:
    """This function checks that a date in another spelling reaches Eurostat as its ISO day."""
    bounds = dict.fromkeys(PERIOD_NAMES, day)
    _, _, sent = through_both(lambda es: es.dataset_json("x", **bounds))
    assert sent[0][2:] == [(name, "2026-11-13") for name in PERIOD_NAMES]


@pytest.mark.parametrize(
    "day",
    [
        "01/11/2026",
        "11/01/2026",
        "1.11.2026",
        "01-11-2026",
        "01/11/2026 08:00",
        "13/11/26",
        "26-11-13",
        "31/02/2026",
        "20261301",
        "2026/02/30",
        "13/13/2026",
    ],
)
def test_a_day_with_two_readings_or_none_raises(day: str) -> None:
    """This function checks that an unclear or impossible date is refused before a request is sent."""
    for name, given in product(PERIOD_NAMES, (day, [day], ("2026", day))):
        error, _, sent = through_both(methodcaller("data", "x", **{name: given}))
        assert isinstance(error, ValueError)
        assert f"which day {name}={day!r} is" in str(error)
        assert "2026-11-01" in str(error)
        assert sent == []


def test_days_in_a_collection() -> None:
    """This function checks that several days are read like one, whatever collection they come in."""
    days = ["2024-01-30", "2024-01-31"]
    for given in (
        [dt.date(2024, 1, 30), "31/01/2024"],
        (dt.date(2024, 1, 30), "20240131"),
        pd.date_range("2024-01-30", periods=2),
        pd.period_range("2024-01-30", periods=2, freq="D"),
        np.array(days, dtype="datetime64[ns]"),
        {pd.Timestamp("2024-01-31"), pd.Timestamp("2024-01-30")},
    ):
        rows, _, sent = through_both(
            methodcaller("data", "x", {"geo": "DE"}, time=given)
        )
        assert [v for k, v in sent[0] if k == "time"] == days
        assert [r["time"] for r in rows] == days


@pytest.mark.parametrize(
    "missing",
    [
        pd.NaT,
        pd.NA,
        float("nan"),
        np.float64("nan"),
        np.datetime64("NaT", "D"),
    ],
)
def test_a_missing_bound_raises(missing: object) -> None:
    """This function checks that a missing date is refused; ``None`` means no bound."""
    error, _, sent = through_both(lambda es: es.data("x", sinceTimePeriod=missing))
    assert isinstance(error, ValueError)
    assert "missing value for 'sinceTimePeriod'" in str(error)
    assert sent == []


def test_dates_are_read_in_period_parameters_only() -> None:
    """This function checks that a code that looks like a date stays the code it is."""
    _, _, sent = through_both(
        lambda es: es.dataset_json("x", {"product": ["20240115", "01/11/2026"]})
    )
    assert [v for k, v in sent[0] if k == "product"] == ["20240115", "01/11/2026"]
