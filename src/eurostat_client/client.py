"""
This module provides the Eurostat client for the EU open statistics dissemination API.

A generic wrapper over the Eurostat dissemination REST API. It works for any
dataset code (e.g. ``sts_inpr_m``, ``iww_go_qnave``, ``tran_hv_frmod``), fetches
the JSON-stat response, and unpacks its flat value array into tidy
per-observation rows with every dimension decoded to both code and label.

JSON-stat packs observations as a single flattened array indexed row-major over
the dimensions in ``id``/``size``; this client unravels that index back into each
dimension's category, so you get dicts like
``{"geo": "DE", "geo_label": "Germany", "time": "2022-Q3", "value": 118.4, ...}``.

Opt-in extras on the DataFrame methods: ``tidy=True`` returns the shared tidy
shape (``date``, dimension columns, ``value``, ``unit``), ``as_polars=True`` a
polars frame. :meth:`Eurostat.update_csv` keeps a CSV extract current,
:meth:`Eurostat.to_parquet` writes Parquet, and :class:`AsyncEurostat` fetches
many datasets concurrently over ``httpx``.

Comext, Eurostat's database of detailed international trade (e.g. ``DS-045409``,
EU trade by CN8 product), has its own endpoint, :data:`COMEXT_BASE`, with the
same API: :meth:`Eurostat.comext` returns a client for it. A requested code that
has no observation in the response (not a code of the dataset, or no data for
the request) issues a :class:`MissingCodesWarning`.

Dependencies: requests and httpx (required); pandas (optional, for the DataFrame
methods) with pyarrow (for Parquet); polars (optional, for ``as_polars=True``).
The shared logging, CLI and polars/Parquet helpers come from ``wrapkit``;
python-fire is only imported when the command line
(:mod:`eurostat_client.cli`) runs.

Example:
    .. code-block:: python

        from eurostat_client import Eurostat

        es = Eurostat()
        rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
        dims = es.dimensions("iww_go_qnave")
        df = es.to_dataframe("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C"})

        trade = Eurostat.comext().to_dataframe(
            "DS-045409",
            {"reporter": "EU", "partner": ["AE", "QA"], "product": "27101999"},
            sinceTimePeriod="2022-01",
        )
"""

from __future__ import annotations  # For postponed evaluation of annotations

import asyncio  # For the async concurrency limit and poll sleeps
import datetime as dt  # For checking the day of a period bound
import re  # For recognising a day in figures
import time  # For timing requests and pacing polls
from pathlib import Path  # For the output file paths
from typing import (
    TYPE_CHECKING,  # For imports needed only by the type checker
    Any,  # For the JSON values and keyword arguments
    ClassVar,  # For the class-level settings
    Literal,  # For the as_polars flag types
    Self,  # For the comext classmethod's return type
    overload,  # For the as_polars return types
)

import requests  # For the sync session and its responses
from wrapkit import http  # For the rate limits, retry policy and throttles
from wrapkit.client import AsyncBaseClient, BaseClient  # For the shared client bases
from wrapkit.io import write_frame  # For the Parquet writer
from wrapkit.log import package_logger  # For the package logger

from eurostat_client.exceptions import ExtractionPendingError  # For the pending error
from eurostat_client.incremental import (
    _key_columns,  # For the columns that identify a row
    _read_existing,  # For loading the stored extract
    _select_new,  # For picking the new and revised rows
    _update_csv,  # For the incremental CSV update
)
from eurostat_client.jsonstat import (
    _as_polars,  # For the polars conversion
    _dataset_items,  # For splitting a multi-dataset answer
    _dimensions,  # For the dimension listing
    _payload_frame,  # For the default-shape DataFrame
    _tidy,  # For the tidy rows
)
from eurostat_client.missing_codes import _warn_missing  # For the missing codes

if TYPE_CHECKING:
    import logging  # For the logger type
    from collections.abc import (
        AsyncIterator,  # For the async row iterator type
        Iterable,  # For the dataset list type
        Iterator,  # For the row iterator type
        Mapping,  # For the filter mapping type
    )

    import httpx  # For the async client and its responses
    import pandas as pd  # For the DataFrame type
    import polars as pl  # For the polars return type
    from wrapkit.incremental import UpdateResult  # For update_extract's outcome


BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"

# Comext, Eurostat's detailed international trade database (datasets such as
# DS-045409, EU trade by CN8 product), is served from its own endpoint with the
# same JSON-stat API. Same host, so it shares the rate limit below.
COMEXT_BASE = (
    "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data"
)


# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI, see ``_configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("eurostat_client").setLevel("DEBUG")``.
_log = package_logger("eurostat_client")


# The User-Agent both clients send (unless a caller's session sets its own).
_USER_AGENT = "eurostat-client/1.0 (+public-data)"

# The default per-request timeout in seconds.
_TIMEOUT = 90

# Eurostat publishes no request rate for the dissemination API. Its fair-use
# rules for big extractions (concurrent requests, requests per period, extraction
# cost) carry no numbers and ask scripts to send one request at a time. This
# client sends at most one request per second, from every client in the process
# together (sync and async share the key).
RATE_LIMIT = http.RateLimit(
    requests_per_second=1.0,
    source=(
        "no published limit; client default "
        "(https://ec.europa.eu/eurostat/web/user-guides/data-browser/"
        "api-data-access/api-detailed-guidelines/api-statistics, read 2026-12-05)"
    ),
)

# The throttle key: every client of this host shares one request budget.
_THROTTLE_KEY = "ec.europa.eu"

# Retry policy shared by both clients: up to five retries of 429/5xx and
# transport errors, backing off 0.8 s, 1.6 s, 3.2 s ... (capped at two minutes).
# A numeric Retry-After on 429/503 is waited out in full up to two minutes;
# a longer one is not retried and the answer is returned (and raised).
_RETRY_POLICY = http.RetryPolicy(max_retries=5, backoff=0.8, max_wait=120.0)

# Default number of requests the async client keeps in flight at once. Eurostat
# asks scripts to send one extraction request at a time, not in parallel.
_DEFAULT_CONCURRENCY = 1

# A big extraction is answered with a "try again later" warning instead of data
# (``{"warning": {"status": 413, "label": "ASYNCHRONOUS_RESPONSE. ..."}}``). The
# client asks again every ``_ASYNC_POLL_INTERVAL`` seconds until the data comes
# or it has waited ``_ASYNC_TIMEOUT`` seconds in all.
_ASYNC_LABEL = "ASYNCHRONOUS_RESPONSE"
_ASYNC_POLL_INTERVAL = 60.0
_ASYNC_TIMEOUT = 900.0

# How a missing value (None, NaN, pandas' NaT and NA) reads as text.
_MISSING = frozenset({"None", "nan", "NaT", "<NA>"})

# The query parameters that hold periods, in lower case.
_PERIOD_PARAMETERS = frozenset({"time", "sincetimeperiod", "untiltimeperiod"})

# A day in figures, with or without a time of day: the year first (2026-11-01,
# 2026/11/1, 20261101; six digits such as 202611 are a month) or last
# (30/11/2026, 30.11.26).
_CLOCK = r"(?:[T ]\d{1,2}:\d{2}\S*)?"
_YEAR_FIRST = re.compile(r"(?!\d{5,7}(?!\d))(\d{4})([-/.]?)(\d\d?)\2(\d\d?)" + _CLOCK)
_YEAR_LAST = re.compile(r"(\d\d?)([-/. ])(\d\d?)\2(\d{4}|\d{2})" + _CLOCK)


def build_session(
    user_agent: str = _USER_AGENT,
) -> requests.Session:
    """
    This function builds a ``requests`` session with the client's User-Agent.

    The session does not retry by itself: :class:`Eurostat` retries each
    request through wrapkit's :class:`~wrapkit.client.BaseClient`, so every
    attempt waits on the rate limit and a server's ``Retry-After`` is
    honoured. Pass it as ``session`` to send another ``user_agent``.

    Args:
        user_agent (str): The ``User-Agent`` header sent with every request.

    Returns:
        requests.Session: The configured session.
    """
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    return session


def _label(payload: object, block: str) -> str:
    """
    This function returns the text of an answer's ``error`` or ``warning`` block.

    Args:
        payload (object): A decoded JSON answer (or ``None`` when the body was
            not JSON).
        block (str): ``"error"`` or ``"warning"``.

    Returns:
        str: The ``label`` of the block, which is an object or a list of them
        (the first counts), on one line; empty when there is none.
    """
    found = payload.get(block) if isinstance(payload, dict) else None
    if isinstance(found, list) and found:
        found = found[0]
    label = found.get("label") if isinstance(found, dict) else None
    return " ".join(str(label or "").split())


def _raise_for_status(
    resp: requests.Response | httpx.Response, payload: object
) -> None:
    """
    This function raises the HTTP library's error for an error status, with Eurostat's reason.

    The error is the library's own (``requests.HTTPError`` or
    ``httpx.HTTPStatusError``, with its ``response``); only the first line of
    its message is longer, when the answer says what is wrong.

    Args:
        resp (requests.Response | httpx.Response): The answer.
        payload (object): Its decoded JSON body, or ``None``.
    """
    try:
        resp.raise_for_status()
    except Exception as exc:
        reason = _label(payload, "error")
        if reason:
            first, *rest = str(exc).splitlines()
            exc.args = ("\n".join([f"{first} - Eurostat's reason: {reason}", *rest]),)
        raise


def _pending_warning(payload: object) -> str | None:
    """
    This function returns the API's "treated asynchronously" warning, if ``payload`` is one.

    Args:
        payload (object): A decoded JSON answer (or ``None`` when the body was
            not JSON).

    Returns:
        str | None: The warning's label, or ``None`` for any other answer.
    """
    label = _label(payload, "warning")
    return label if label.startswith(_ASYNC_LABEL) else None


def _json_or_none(resp: requests.Response | httpx.Response) -> Any:  # ruff: ignore[any-type] - decoded JSON has no static type
    """
    This function decodes a response body as JSON, or returns ``None`` when it is not JSON.

    Args:
        resp (requests.Response | httpx.Response): The response.

    Returns:
        Any: The decoded body, or ``None``.
    """
    try:
        return resp.json()
    except ValueError:  # requests' and httpx's JSON errors are ValueErrors
        return None


def _check_poll_args(interval: float, timeout: float) -> None:
    """
    This function validates the polling settings for asynchronous answers.

    Args:
        interval (float): Seconds between two polls.
        timeout (float): Most seconds to wait between polls; ``0`` raises at
            once.

    Raises:
        ValueError: If ``interval`` is not positive or ``timeout`` is negative.
    """
    if not interval > 0:
        msg = f"async_poll_interval must be positive, got {interval!r}."
        raise ValueError(msg)
    if not timeout >= 0:
        msg = f"async_timeout must be zero or positive, got {timeout!r}."
        raise ValueError(msg)


def _pending_message(dataset: str, label: str, timeout: float) -> str:
    """
    This function builds the message of :class:`ExtractionPendingError`.

    Args:
        dataset (str): The dataset code.
        label (str): The API's warning label.
        timeout (float): How long the client waited to poll, in seconds.

    Returns:
        str: The message.
    """
    return (
        f"Eurostat is still preparing {dataset} after {timeout:g} s ({label}). "
        "Send the same request again later; in Python, a larger async_timeout "
        "waits longer."
    )


class _EurostatBase:
    """
    This class holds the settings and hooks both clients share.

    The class attributes are the settings wrapkit's
    :class:`~wrapkit.client.BaseClient` and
    :class:`~wrapkit.client.AsyncBaseClient` read: the data endpoint, the
    timeout, :data:`RATE_LIMIT` under the ``ec.europa.eu`` throttle key (one
    budget for every client, sync and async), the retry policy and the
    package logger. The API needs no key. The hooks keep the client's own
    behaviour: the request log line shows the query as a dict (``_announce``),
    every answer is left to ``dataset_json`` (``_check``), which polls an
    extraction Eurostat treats asynchronously and then raises the HTTP
    library's error for an error status, and ``repr`` names the endpoint and
    the language (``_repr_fields``).
    """

    distribution: ClassVar[str] = "eurostat-client"
    project_url: ClassVar[str] = "https://github.com/hmorao95/eurostat-client"
    default_base_url: ClassVar[str] = BASE
    default_timeout: ClassVar[float] = _TIMEOUT
    rate_limit: ClassVar[http.RateLimit | None] = RATE_LIMIT
    throttle_key: ClassVar[str | None] = _THROTTLE_KEY
    retry_policy: ClassVar[http.RetryPolicy] = _RETRY_POLICY
    logger: ClassVar[logging.Logger] = _log
    # Answers are read with the encoding requests or httpx choose, as before.
    response_encoding: ClassVar[str | None] = None
    # A caller's session that sets its own User-Agent keeps it, as before.
    force_user_agent: ClassVar[bool] = False

    # Set by the client classes and wrapkit's base classes.
    base_url: str
    lang: str
    timeout: float

    @property
    def base(self) -> str:
        """
        This method returns the data endpoint every request goes to, without trailing slash.

        Returns:
            str: wrapkit's ``base_url``, under the name the client has always
            used; assigning it redirects later requests.
        """
        return self.base_url

    @base.setter
    def base(self, value: str) -> None:
        """
        This method points later requests at another endpoint.

        Args:
            value (str): The new data endpoint.
        """
        self.base_url = value

    def _announce(
        self,
        method: str,
        label: str,
        pairs: list[tuple[str, Any]],
        body: object = None,
    ) -> None:
        """
        This method logs a request at DEBUG: method, dataset and the query as a dict.

        The API needs no key, so the full query is safe to log.

        Args:
            method (str): The HTTP method.
            label (str): The dataset code.
            pairs (list[tuple[str, Any]]): The query parameters.
            body (object): The request body (none: every request is a GET).
        """
        del body
        self.logger.debug("%s %s %s", method, label, dict(pairs))

    def _check(self, resp: requests.Response | httpx.Response, label: str) -> None:  # ruff: ignore[unused-self] - a wrapkit hook
        """
        This method accepts every answer: ``dataset_json`` reads it.

        An extraction Eurostat treats asynchronously may come with any status,
        so ``dataset_json`` first polls it, then raises the HTTP library's
        error (``requests.HTTPError`` or ``httpx.HTTPStatusError``) for an
        error status.

        Args:
            resp (requests.Response | httpx.Response): The answer.
            label (str): The dataset code.
        """
        del resp, label

    def _repr_fields(self) -> dict[str, object]:
        """
        This method returns what ``repr`` shows: the endpoint, the language and the timeout.

        Returns:
            dict[str, object]: ``base``, ``lang`` and ``timeout``.
        """
        return {"base": self.base, "lang": self.lang, "timeout": self.timeout}


class Eurostat(_EurostatBase, BaseClient):
    """
    This class is a wrapper over the Eurostat dissemination API (JSON-stat).

    The API is public and needs no key. Every request goes through
    :meth:`dataset_json`, which adds ``format=JSON`` and the client language.
    Each attempt (retries and polls included) waits on a throttle that keeps
    to :data:`RATE_LIMIT`, shared with every other client in the process.
    The session, the User-Agent, the throttle and the retries come from
    wrapkit's :class:`~wrapkit.client.BaseClient`; use the client as a
    context manager, or call :meth:`close`, to close a session it created.

    Attributes:
        base (str): The dissemination API data endpoint, without trailing slash.
        session (requests.Session): The HTTP session used for every request.
        timeout (int): The per-request timeout in seconds.
        lang (str): The label language (``en``, ``fr`` or ``de``).
        async_poll_interval (float): Seconds between two polls of an extraction
            Eurostat treats asynchronously.
        async_timeout (float): Most seconds to spend waiting between polls
            before raising :class:`ExtractionPendingError`.
    """

    # The async counterpart, also reachable as ``Eurostat.AsyncAPI`` (assigned
    # below the class definition of :class:`AsyncEurostat`).
    AsyncAPI: ClassVar[type[AsyncEurostat]]

    def __init__(  # ruff: ignore[too-many-parameters] - keyword-only rate and polling knobs
        self,
        base: str = BASE,
        session: requests.Session | None = None,
        timeout: int = _TIMEOUT,
        lang: str = "en",
        *,
        requests_per_second: float | None = None,
        async_poll_interval: float = _ASYNC_POLL_INTERVAL,
        async_timeout: float = _ASYNC_TIMEOUT,
    ) -> None:
        """
        This method creates a client.

        Args:
            base (str): The data endpoint URL; a trailing slash is stripped.
            session (requests.Session | None): A session to reuse (never closed
                by the client); a User-Agent it sets is kept. By default the
                client makes (and closes) its own, which sends
                :func:`build_session`'s User-Agent.
            timeout (int): The per-request timeout in seconds.
            lang (str): The label language sent as the ``lang`` parameter.
            requests_per_second (float | None): A slower rate than
                :data:`RATE_LIMIT` (one request per second); ``None`` or ``0``
                means the limit itself. The throttle cannot be turned off.
            async_poll_interval (float): Seconds between two polls when Eurostat
                answers "treated asynchronously, try again later".
            async_timeout (float): Most seconds to spend waiting between polls
                before raising :class:`ExtractionPendingError`; ``0`` raises at
                once.

        Raises:
            wrapkit.http.RateLimitError: If ``requests_per_second`` is faster
                than :data:`RATE_LIMIT`.
            ValueError: If the polling settings are not positive.
        """  # ruff: ignore[extraneous-docstring-exception] - raised by wrapkit.http.Throttle and _check_poll_args
        _check_poll_args(async_poll_interval, async_timeout)
        self.lang = lang
        super().__init__(
            base_url=base.rstrip("/"),
            session=session,
            timeout=timeout,
            requests_per_second=requests_per_second,
        )
        self.user_agent = _USER_AGENT
        self.async_poll_interval = async_poll_interval
        self.async_timeout = async_timeout

    @property
    def throttle(self) -> http.Throttle:
        """
        This method returns the throttle every attempt waits on.

        Returns:
            wrapkit.http.Throttle: The throttle, shared by key with every
            client of the host.
        """
        return self._throttle

    @classmethod
    def comext(cls, **kwargs: Any) -> Self:
        """
        This method creates a client for Comext, Eurostat's international trade database.

        Comext (detailed trade in goods by CN8 product, partner and flow, e.g.
        dataset ``DS-045409``) is served from :data:`COMEXT_BASE` with the same
        JSON-stat API, so every method works on it unchanged. Its requests
        share the rate limit with every other client.

        Args:
            **kwargs (Any): Any constructor argument except ``base``.

        Returns:
            Self: A client whose ``base`` is :data:`COMEXT_BASE`.
        """
        return cls(base=COMEXT_BASE, **kwargs)

    # ---- raw fetch -----------------------------------------------------

    def dataset_json(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, Any]:
        """
        This method fetches the raw JSON-stat payload for a dataset.

        ``filters`` maps a dimension to a code or a list of codes (sent as
        repeated query keys, e.g. ``{"geo": ["DE", "FR"]}``); a tuple, a set,
        an array, a pandas column or a generator does the same as the list. An
        empty collection, or one with a missing value, raises ``ValueError``.
        ``extra`` passes through any other query parameter, such as
        ``sinceTimePeriod``, ``untilTimePeriod``, ``time`` or ``lang``. A date
        in the first three is sent as its ISO day; one that can be read two
        ways (``01/11/2026``) raises ``ValueError``. Eurostat leaves out a
        month that such a day falls inside: monthly data since ``2026-02-15``
        start in March, since ``2026-02`` in February.

        A filter code with no observation in the response (see
        :class:`MissingCodesWarning`) is reported with that warning.

        Args:
            dataset (str): The Eurostat dataset code, e.g. ``iww_go_qnave``.
            filters (dict[str, Any] | None): Dimension filters.
            **extra (Any): Further query parameters.

        Returns:
            dict[str, Any]: The decoded JSON-stat payload.

        Raises:
            ExtractionPendingError: If Eurostat still treats the request
                asynchronously after ``async_timeout`` seconds of polling.
        """
        params = _query(self.lang, filters, extra)
        waited = 0.0  # seconds spent waiting to poll again
        while True:
            # ``_send`` logs the request (``_announce``); the elapsed time
            # includes any retry backoff and throttle wait.
            started = time.monotonic()
            resp = self._send("GET", dataset, params=params)
            _log.debug(
                "HTTP %s for %s in %.2fs",
                resp.status_code,
                dataset,
                time.monotonic() - started,
            )
            body = _json_or_none(resp)
            label = _pending_warning(body)
            if label is None:
                break
            if waited + self.async_poll_interval > self.async_timeout:
                msg = _pending_message(dataset, label, self.async_timeout)
                raise ExtractionPendingError(msg)
            _log.info(
                "%s is treated asynchronously; asking again in %gs",
                dataset,
                self.async_poll_interval,
            )
            time.sleep(self.async_poll_interval)
            waited += self.async_poll_interval
        # Raises requests.HTTPError for 4xx/5xx responses.
        _raise_for_status(resp, body)
        # A body that is not JSON raises its decode error here.
        payload: dict[str, Any] = resp.json() if body is None else body
        _warn_missing(dataset, payload, params)
        return payload

    # ---- tidy observations --------------------------------------------

    def iter_data(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        include_labels: bool = True,
        **extra: Any,
    ) -> Iterator[dict[str, Any]]:
        """
        This method yields one tidy dict per observation, decoding every dimension.

        Only cells that carry a value are yielded (JSON-stat omits empties).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters (see :meth:`dataset_json`).
            include_labels (bool): Add a ``<dim>_label`` field next to each code.
            **extra (Any): Further query parameters.

        Yields:
            dict[str, Any]: One observation: each dimension's code (and label),
            ``value`` and, when present, ``flag``.
        """
        payload = self.dataset_json(dataset, filters, **extra)
        count = 0
        for row in _tidy(payload, include_labels=include_labels):
            count += 1
            yield row
        _log.info("Fetched %d observations from %s", count, dataset)

    def data(
        self, dataset: str, filters: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        """
        This method returns all observations as a list (see :meth:`iter_data`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): ``include_labels`` and further query parameters.

        Returns:
            list[dict[str, Any]]: The tidy observations.
        """
        return list(self.iter_data(dataset, filters, **kwargs))

    def dimensions(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, dict[str, Any]]:
        """
        This method describes the dataset's dimensions, in order.

        Pass a tight ``filters`` (e.g. one geo, one time) to keep the metadata
        request small.

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **extra (Any): Further query parameters.

        Returns:
            dict[str, dict[str, Any]]: ``{dim_id: {"label": ..., "categories":
            {code: label}}}``, categories in their API order.
        """
        return _dimensions(self.dataset_json(dataset, filters, **extra))

    # ---- optional pandas ----------------------------------------------

    def _frame(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        include_labels: bool = True,
        **extra: Any,
    ) -> pd.DataFrame:
        """
        This method fetches a dataset into a pandas DataFrame, default or tidy shape.

        The single place the DataFrame methods (:meth:`to_dataframe`, the
        writers and the incremental update) fetch through, so they all honour
        ``tidy`` the same way.

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            tidy (bool): Return the tidy shape (see :meth:`to_dataframe`).
            include_labels (bool): Add ``<dim>_label`` columns (default shape
                only; the tidy shape keeps codes).
            **extra (Any): Further query parameters.

        Returns:
            pd.DataFrame: One row per observation.
        """
        payload = self.dataset_json(dataset, filters, **extra)
        frame = _payload_frame(payload, tidy=tidy, include_labels=include_labels)
        _log.info("Fetched %d observations from %s", len(frame), dataset)
        return frame

    @overload
    def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: Literal[False] = False,
        **kwargs: Any,
    ) -> pd.DataFrame: ...

    @overload
    def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: Literal[True],
        **kwargs: Any,
    ) -> pl.DataFrame: ...

    def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: bool = False,
        **kwargs: Any,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method returns the observations as a pandas (or polars) DataFrame.

        By default the frame has one column per dimension code, a
        ``<dim>_label`` column next to each (unless ``include_labels=False``),
        ``value`` and, when any observation carries one, ``flag``. A request
        that matches no observation gives an empty frame with these columns
        (``value`` as ``float64``, no ``flag``), in either shape.

        With ``tidy=True`` it has exactly the columns ``date``, the dimension
        codes, ``value`` and ``unit``, in that order: ``date`` is the start of
        the period (``2022`` -> 2022-01-01, ``2022-Q3`` -> 2022-07-01,
        ``2022-S2`` -> 2022-07-01, ``2022-W05`` -> that ISO week's Monday) as a
        tz-naive ``datetime64[ns]``; every other JSON-stat dimension except
        ``unit`` becomes a string column named after its (snake-cased) id, e.g.
        ``freq``, ``geo``, ``nace_r2``; ``value`` is ``float64``; and ``unit`` holds
        the code of the dataset's ``unit`` dimension (``<NA>`` when it has
        none). Labels and status flags are dropped. Rows are sorted by the
        dimension columns, then ``unit``, then ``date``.

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            tidy (bool): Return the tidy shape described above.
            as_polars (bool): Return a ``polars.DataFrame`` (needs the
                ``polars`` extra); works with either shape.
            **kwargs (Any): ``include_labels`` and further query parameters.

        Returns:
            pd.DataFrame | pl.DataFrame: One row per observation.
        """
        frame = self._frame(dataset, filters, tidy=tidy, **kwargs)
        return _as_polars(frame) if as_polars else frame

    @overload
    def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: Literal[False] = False,
        **kwargs: Any,
    ) -> dict[str, pd.DataFrame]: ...

    @overload
    def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: Literal[True],
        **kwargs: Any,
    ) -> dict[str, pl.DataFrame]: ...

    def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: bool = False,
        **kwargs: Any,
    ) -> dict[str, pd.DataFrame] | dict[str, pl.DataFrame]:
        """
        This method fetches several datasets, one :meth:`to_dataframe` call each.

        The sync twin of :meth:`AsyncEurostat.to_dataframes`, which fetches the
        same datasets concurrently.

        Args:
            datasets (Mapping[str, dict[str, Any] | None] | Iterable[str]):
                Dataset codes mapped to their filters, or just the codes.
            tidy (bool): Return the tidy shape (see :meth:`to_dataframe`).
            as_polars (bool): Return polars frames.
            **kwargs (Any): ``include_labels`` and query parameters applied to
                every dataset.

        Returns:
            dict[str, pd.DataFrame] | dict[str, pl.DataFrame]: One frame per
            dataset code, in the order given.
        """
        # Read once and checked before the first request: a generator in
        # ``kwargs`` serves every dataset.
        kwargs = _as_sent(kwargs)
        items = [(c, _as_sent(f or {})) for c, f in _dataset_items(datasets)]
        frames = {
            code: self._frame(code, filters, tidy=tidy, **kwargs)
            for code, filters in items
        }
        if as_polars:
            return {code: _as_polars(frame) for code, frame in frames.items()}
        return frames

    # ---- writers and incremental update -------------------------------

    def to_parquet(
        self,
        path: str | Path,
        dataset: str,
        filters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Path:
        """
        This method fetches a dataset and writes it to a Parquet file in one step.

        Uses pandas' ``pyarrow`` engine (part of the ``pandas`` extra).

        Args:
            path (str | Path): Destination ``.parquet`` path.
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): Forwarded to :meth:`to_dataframe` (``tidy``,
                ``include_labels`` and query parameters).

        Returns:
            Path: The path that was written.
        """
        frame = self._frame(dataset, filters, **kwargs)
        path = write_frame(frame, path, "parquet")
        _log.info("Wrote %d rows to %s", len(frame), path)
        return path

    def new_observations(
        self,
        existing: pd.DataFrame | str | Path,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        include_revisions: bool = True,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        This method fetches only the observations missing from an already-extracted set.

        Given what has already been pulled (a DataFrame, or the path of a CSV
        written by :meth:`update_csv` or ``to_dataframe(...).to_csv``), this
        fetches the dataset again and returns only the rows not held yet. With
        ``include_revisions`` (the default) it also returns rows whose value or
        flag Eurostat has since revised.

        A row is identified by its dimension codes (including ``time`` and
        ``unit``); in the tidy shape by ``date``, the dimension columns and
        ``unit``. Labels never count, so a relabelled category is not "new".
        Pass the same ``tidy`` setting the extract was made with.

        Args:
            existing (pd.DataFrame | str | Path): The prior extract, as a
                DataFrame or a CSV path (a missing file counts as empty).
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            include_revisions (bool): Also return revised observations.
            **kwargs (Any): Forwarded to :meth:`to_dataframe` (``tidy``,
                ``include_labels`` and query parameters).

        Returns:
            pd.DataFrame: The new (and revised) rows, in the fetched shape;
            empty when ``existing`` is up to date.
        """
        fresh = self._frame(dataset, filters, **kwargs)
        prior = _read_existing(existing, fresh)
        new = _select_new(
            fresh,
            prior,
            _key_columns(fresh),
            include_revisions=include_revisions,
        )
        _log.info(
            "%s: %d new/revised rows versus the existing extract", dataset, len(new)
        )
        return new

    def update_csv(
        self,
        path: str | Path,
        dataset: str,
        filters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> pd.DataFrame:
        """
        This method incrementally updates a CSV extract with new and revised observations.

        On the first run (the file does not exist yet) this writes the full
        extract and returns it. Later runs read the CSV, fetch the dataset
        again and upsert on the row key (see :meth:`new_observations`): new
        observations are appended, revised values and flags overwrite the old
        ones, and rows no longer in the fresh pull (e.g. outside a moving
        ``sinceTimePeriod`` window) are kept. If nothing changed, or the fresh
        pull has no observations, the file is left untouched (and not created
        on a first run). The file is written through wrapkit, so the same
        extract has the same bytes on every run. Use the same ``tidy`` and
        ``include_labels`` settings on every run: a file of another shape
        (any other difference in columns than ``flag``) raises
        ``wrapkit.incremental.SchemaChangeError`` and stays as it is.

        Args:
            path (str | Path): The CSV to create or update in place.
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): Forwarded to :meth:`to_dataframe` (``tidy``,
                ``include_labels`` and query parameters).

        Returns:
            pd.DataFrame: The rows that were added or revised; empty when the
            file was already up to date.
        """
        fresh = self._frame(dataset, filters, **kwargs)
        result = _update_csv(Path(path), fresh)
        return fresh if result is None else result.changes

    def update_extract(
        self,
        path: str | Path,
        dataset: str,
        filters: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> UpdateResult | None:
        """
        This method updates a CSV extract like :meth:`update_csv` and returns the whole outcome.

        Args:
            path (str | Path): The CSV to create or update in place.
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): Forwarded to :meth:`to_dataframe`.

        Returns:
            UpdateResult | None: wrapkit's outcome (the changed rows, the
            ``new``, ``revised`` and ``rows`` counts, and ``summary()``, the
            status line); ``None`` when the pull was empty and the file was
            left as it is.
        """
        return _update_csv(Path(path), self._frame(dataset, filters, **kwargs))


def _iso_day(name: str, period: Any) -> Any:  # ruff: ignore[any-type] - a period comes as text, a number or a date
    """
    This function gives a day the form Eurostat uses, ``2026-11-01``.

    A date object, a date with a time of day (which is left out) and a date in
    figures are read as that day. Every other value is returned as it is: the
    periods Eurostat knows (``2024``, ``2024-S2``, ``2024-Q3``, ``2024-03``,
    ``2024-W05``, ``2024-03-15``) and what it may refuse itself.

    Args:
        name (str): The query parameter, for the message.
        period (Any): One period.

    Returns:
        Any: The day as text, or ``period`` itself.

    Raises:
        ValueError: If the day has two readings, such as ``01/11/2026`` or a
            year in two digits, or does not exist.
    """
    text = str(period).strip()
    clear = True
    if found := _YEAR_FIRST.fullmatch(text):
        year, month, day = int(found[1]), int(found[3]), int(found[4])
        if f"{found[1]}-{month:02}-{day:02}" == str(period):
            return period
    elif found := _YEAR_LAST.fullmatch(text):
        year = int(found[4])
        month, day = sorted((int(found[1]), int(found[3])))
        # The larger figure is the day if it cannot be a month; 05/05 is one day.
        clear = len(found[4]) > 2 and (month == day or day > 12)  # ruff: ignore[magic-value-comparison] - digits of a year, months of a year
    else:
        return period
    msg = (
        f"cannot tell which day {name}={period!r} is; write the year first and in "
        "full, such as 2026-11-01"
    )
    if not clear:
        raise ValueError(msg)
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError as exc:
        raise ValueError(msg) from exc


def _as_sent(params: Mapping[str, Any]) -> dict[str, Any]:
    """
    This function gives query parameters the one form both HTTP libraries send alike.

    Several codes may come in any collection: a list, a tuple, a set, an array,
    a pandas column or index, dictionary keys or a generator. ``requests``
    would accept each, but httpx sends anything except a list or a tuple as one
    code. A list or a tuple keeps its form, so a snapshot recorded with it is
    still found; any other collection becomes a list of its codes as text, each
    once, in the collection's order. A set has no fixed order (it may change
    from one Python process to the next), so its codes are sorted. Dates in the
    period parameters are written as Eurostat writes them (:func:`_iso_day`).

    Args:
        params (Mapping[str, Any]): The parameters as the caller gave them.

    Returns:
        dict[str, Any]: The same parameters, each a single value, a list or a
        tuple; giving them to this function again changes nothing.

    Raises:
        ValueError: If a collection is empty, which the HTTP libraries would
            drop (fetching every category instead), or a value is missing
            (NaN, NaT, NA, or ``None`` in a collection).
    """
    sent: dict[str, Any] = {}
    for name, given in params.items():
        # numpy's array without a dimension holds one code.
        value = str(given) if getattr(given, "shape", None) == () else given
        single = isinstance(value, (str, bytes)) or not hasattr(value, "__iter__")
        codes = [value] if single else list(value)
        if not codes:
            msg = f"empty filter list for {name!r}; pass at least one code or omit it"
            raise ValueError(msg)
        if value is not None and any(
            not isinstance(code, str) and str(code) in _MISSING
            for code in ([given] if single else codes)
        ):
            msg = f"missing value for {name!r}; leave it out"
            raise ValueError(msg)
        if str(name).casefold() in _PERIOD_PARAMETERS:
            codes = [_iso_day(name, code) for code in codes]
        if single:
            sent[name] = codes[0]
        elif isinstance(value, (list, tuple)):
            sent[name] = tuple(codes) if isinstance(value, tuple) else codes
        else:
            texts = dict.fromkeys(str(code) for code in codes)
            unordered = isinstance(value, (set, frozenset))
            sent[name] = sorted(texts) if unordered else list(texts)
    return sent


def _query(
    lang: str, filters: dict[str, Any] | None, extra: dict[str, Any]
) -> dict[str, Any]:
    """
    This function builds the query parameters of a dataset request.

    Shared by the sync and async clients so both send identical queries:
    ``format=JSON`` and the label language, then the dimension filters, then
    any extra parameter (which may override ``lang``), in the form of
    :func:`_as_sent`, which refuses an empty collection of codes.

    Args:
        lang (str): The client's label language.
        filters (dict[str, Any] | None): Dimension filters.
        extra (dict[str, Any]): Further query parameters.

    Returns:
        dict[str, Any]: The query parameters.
    """
    return _as_sent({"format": "JSON", "lang": lang, **(filters or {}), **extra})


# --------------------------------------------------------------------------- #
# Async client
# --------------------------------------------------------------------------- #


class AsyncEurostat(_EurostatBase, AsyncBaseClient):
    """
    This class is the async counterpart of :class:`Eurostat`, backed by ``httpx.AsyncClient``.

    Mirrors the read surface of :class:`Eurostat` (:meth:`dataset_json`,
    :meth:`iter_data`, :meth:`data`, :meth:`dimensions`, :meth:`to_dataframe`
    with ``tidy`` / ``as_polars``, and :meth:`to_dataframes`) with the same
    arguments and output, but every network method is a coroutine. At most
    ``max_concurrency`` requests are in flight at once (one by default, as
    Eurostat asks), and every attempt waits on the same rate limit as the sync
    client (:data:`RATE_LIMIT`, one budget for both). Transient failures (HTTP
    429 and 5xx, connection errors) are retried with the sync client's policy,
    and an extraction Eurostat treats asynchronously is polled the same way.

    The sync client has no disk cache, so neither has this one. The API needs
    no key, so there is nothing to redact from ``httpx``'s INFO request log
    lines. The ``httpx`` client, the User-Agent, the throttle and the retries
    come from wrapkit's :class:`~wrapkit.client.AsyncBaseClient`.

    Use it as an async context manager so the HTTP client is closed (or call
    :meth:`aclose`)::

        async with AsyncEurostat() as es:
            frames = await es.to_dataframes(
                {"sts_inpr_m": {"geo": "DE"}, "prc_hicp_manr": {"geo": "DE"}},
                tidy=True,
            )

    It is also reachable as :attr:`Eurostat.AsyncAPI`.

    Attributes:
        base (str): The dissemination API data endpoint, without trailing slash.
        timeout (float): The per-request timeout in seconds.
        lang (str): The label language (``en``, ``fr`` or ``de``).
        max_concurrency (int): The most requests in flight at once.
        async_poll_interval (float): Seconds between two polls of an extraction
            Eurostat treats asynchronously.
        async_timeout (float): Most seconds to spend waiting between polls
            before raising :class:`ExtractionPendingError`.
    """

    def __init__(  # ruff: ignore[too-many-parameters] - mirrors Eurostat's constructor plus keyword-only async knobs
        self,
        base: str = BASE,
        client: httpx.AsyncClient | None = None,
        timeout: float = _TIMEOUT,
        lang: str = "en",
        *,
        max_concurrency: int = _DEFAULT_CONCURRENCY,
        user_agent: str = _USER_AGENT,
        requests_per_second: float | None = None,
        async_poll_interval: float = _ASYNC_POLL_INTERVAL,
        async_timeout: float = _ASYNC_TIMEOUT,
    ) -> None:
        """
        This method creates an async client.

        Args:
            base (str): The data endpoint URL; a trailing slash is stripped.
            client (httpx.AsyncClient | None): A client to reuse (never closed
                by this object); a User-Agent it sets is kept. By default one
                is created with the object and closed by :meth:`aclose`.
            timeout (float): The per-request timeout in seconds.
            lang (str): The label language sent as the ``lang`` parameter.
            max_concurrency (int): The most requests in flight at once.
            user_agent (str): The ``User-Agent`` sent, unless ``client`` sets
                its own.
            requests_per_second (float | None): As for :class:`Eurostat`: only
                slower than :data:`RATE_LIMIT`; ``None`` means the limit.
            async_poll_interval (float): As for :class:`Eurostat`.
            async_timeout (float): As for :class:`Eurostat`.

        Raises:
            ValueError: If ``max_concurrency`` is not positive, or the polling
                settings are not positive.
            wrapkit.http.RateLimitError: If ``requests_per_second`` is faster
                than :data:`RATE_LIMIT`.
        """  # ruff: ignore[extraneous-docstring-exception] - RateLimitError is raised by wrapkit.http.AsyncThrottle
        if max_concurrency < 1:
            msg = f"max_concurrency must be at least 1, got {max_concurrency}."
            raise ValueError(msg)
        _check_poll_args(async_poll_interval, async_timeout)
        self.lang = lang
        super().__init__(
            base_url=base.rstrip("/"),
            session=client,
            timeout=timeout,
            requests_per_second=requests_per_second,
        )
        self.user_agent = user_agent
        self.async_poll_interval = async_poll_interval
        self.async_timeout = async_timeout
        self.max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)

    @classmethod
    def comext(cls, **kwargs: Any) -> Self:
        """
        This method creates an async client for Comext (async :meth:`Eurostat.comext`).

        Args:
            **kwargs (Any): Any constructor argument except ``base``.

        Returns:
            Self: An async client whose ``base`` is :data:`COMEXT_BASE`.
        """
        return cls(base=COMEXT_BASE, **kwargs)

    @property
    def throttle(self) -> http.AsyncThrottle:
        """
        This method returns the throttle every attempt waits on.

        Returns:
            wrapkit.http.AsyncThrottle: The throttle, shared by key with every
            client of the host, the sync ones included.
        """
        return self._throttle

    async def dataset_json(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, Any]:
        """
        This method fetches the raw JSON-stat payload (async :meth:`Eurostat.dataset_json`).

        Args:
            dataset (str): The Eurostat dataset code, e.g. ``iww_go_qnave``.
            filters (dict[str, Any] | None): Dimension filters.
            **extra (Any): Further query parameters.

        Returns:
            dict[str, Any]: The decoded JSON-stat payload.

        Raises:
            ExtractionPendingError: If Eurostat still treats the request
                asynchronously after ``async_timeout`` seconds of polling.
        """
        params = _query(self.lang, filters, extra)
        # requests leaves out a parameter that is None; httpx would send it empty.
        given = {name: value for name, value in params.items() if value is not None}
        waited = 0.0  # seconds spent waiting to poll again
        while True:
            # The slot is held for one fetch (with its retries), not while
            # waiting to poll again.
            async with self._semaphore:
                started = time.monotonic()
                resp = await self._send("GET", dataset, params=given)
                _log.debug(
                    "HTTP %s for %s in %.2fs",
                    resp.status_code,
                    dataset,
                    time.monotonic() - started,
                )
            body = _json_or_none(resp)
            label = _pending_warning(body)
            if label is None:
                break
            if waited + self.async_poll_interval > self.async_timeout:
                msg = _pending_message(dataset, label, self.async_timeout)
                raise ExtractionPendingError(msg)
            _log.info(
                "%s is treated asynchronously; asking again in %gs",
                dataset,
                self.async_poll_interval,
            )
            await asyncio.sleep(self.async_poll_interval)
            waited += self.async_poll_interval
        # Raises httpx.HTTPStatusError for 4xx/5xx responses.
        _raise_for_status(resp, body)
        # A body that is not JSON raises its decode error here.
        payload: dict[str, Any] = resp.json() if body is None else body
        _warn_missing(dataset, payload, params)
        return payload

    async def iter_data(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        include_labels: bool = True,
        **extra: Any,
    ) -> AsyncIterator[dict[str, Any]]:
        """
        This method yields one tidy dict per observation (async :meth:`Eurostat.iter_data`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            include_labels (bool): Add a ``<dim>_label`` field next to each code.
            **extra (Any): Further query parameters.

        Yields:
            dict[str, Any]: One observation.
        """
        payload = await self.dataset_json(dataset, filters, **extra)
        count = 0
        for row in _tidy(payload, include_labels=include_labels):
            count += 1
            yield row
        _log.info("Fetched %d observations from %s", count, dataset)

    async def data(
        self, dataset: str, filters: dict[str, Any] | None = None, **kwargs: Any
    ) -> list[dict[str, Any]]:
        """
        This method returns all observations as a list (async :meth:`Eurostat.data`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): ``include_labels`` and further query parameters.

        Returns:
            list[dict[str, Any]]: The tidy observations.
        """
        return [row async for row in self.iter_data(dataset, filters, **kwargs)]

    async def dimensions(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, dict[str, Any]]:
        """
        This method describes the dataset's dimensions (async :meth:`Eurostat.dimensions`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **extra (Any): Further query parameters.

        Returns:
            dict[str, dict[str, Any]]: ``{dim_id: {"label": ..., "categories":
            {code: label}}}``.
        """
        return _dimensions(await self.dataset_json(dataset, filters, **extra))

    async def _frame(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        include_labels: bool = True,
        **extra: Any,
    ) -> pd.DataFrame:
        """
        This method fetches a dataset into a pandas DataFrame (async :meth:`Eurostat._frame`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            tidy (bool): Return the tidy shape.
            include_labels (bool): Add ``<dim>_label`` columns (default shape).
            **extra (Any): Further query parameters.

        Returns:
            pd.DataFrame: One row per observation.
        """
        payload = await self.dataset_json(dataset, filters, **extra)
        frame = _payload_frame(payload, tidy=tidy, include_labels=include_labels)
        _log.info("Fetched %d observations from %s", len(frame), dataset)
        return frame

    @overload
    async def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: Literal[False] = False,
        **kwargs: Any,
    ) -> pd.DataFrame: ...

    @overload
    async def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: Literal[True],
        **kwargs: Any,
    ) -> pl.DataFrame: ...

    async def to_dataframe(
        self,
        dataset: str,
        filters: dict[str, Any] | None = None,
        *,
        tidy: bool = False,
        as_polars: bool = False,
        **kwargs: Any,
    ) -> pd.DataFrame | pl.DataFrame:
        """
        This method returns the observations as a DataFrame (async :meth:`Eurostat.to_dataframe`).

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            tidy (bool): Return the tidy shape (``date``, dimensions, ``value``,
                ``unit``).
            as_polars (bool): Return a ``polars.DataFrame``.
            **kwargs (Any): ``include_labels`` and further query parameters.

        Returns:
            pd.DataFrame | pl.DataFrame: One row per observation, identical to
            the sync client's.
        """
        frame = await self._frame(dataset, filters, tidy=tidy, **kwargs)
        return _as_polars(frame) if as_polars else frame

    @overload
    async def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: Literal[False] = False,
        **kwargs: Any,
    ) -> dict[str, pd.DataFrame]: ...

    @overload
    async def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: Literal[True],
        **kwargs: Any,
    ) -> dict[str, pl.DataFrame]: ...

    async def to_dataframes(
        self,
        datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
        *,
        tidy: bool = False,
        as_polars: bool = False,
        **kwargs: Any,
    ) -> dict[str, pd.DataFrame] | dict[str, pl.DataFrame]:
        """
        This method fetches several datasets concurrently (async :meth:`Eurostat.to_dataframes`).

        All requests are started at once and the ``max_concurrency`` limit
        keeps at most that many in flight.

        Args:
            datasets (Mapping[str, dict[str, Any] | None] | Iterable[str]):
                Dataset codes mapped to their filters, or just the codes.
            tidy (bool): Return the tidy shape.
            as_polars (bool): Return polars frames.
            **kwargs (Any): ``include_labels`` and query parameters applied to
                every dataset.

        Returns:
            dict[str, pd.DataFrame] | dict[str, pl.DataFrame]: One frame per
            dataset code, in the order given.
        """
        # As in the sync client: read once and checked before the first request.
        kwargs = _as_sent(kwargs)
        items = [(c, _as_sent(f or {})) for c, f in _dataset_items(datasets)]
        results = await asyncio.gather(
            *(
                self._frame(code, filters, tidy=tidy, **kwargs)
                for code, filters in items
            )
        )
        frames = {code: frame for (code, _), frame in zip(items, results, strict=True)}
        if as_polars:
            return {code: _as_polars(frame) for code, frame in frames.items()}
        return frames


# The async client is also reachable as ``Eurostat.AsyncAPI`` (as in eia-api).
Eurostat.AsyncAPI = AsyncEurostat
