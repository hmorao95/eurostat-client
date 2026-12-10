"""
Eurostat client: the EU open statistics dissemination API.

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
python-fire is only imported when :func:`main` runs.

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

from __future__ import annotations

import asyncio  # Backs the async client's concurrency limit and poll sleeps.
import json
import re  # Parses Eurostat time codes and snake-cases dimension ids.
import time  # Times each request for the debug log and paces polls.
import warnings  # Reports requested codes that have no observation.
from collections.abc import Mapping
from datetime import datetime
from math import prod
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Literal, Self, TextIO, overload

import httpx  # Async HTTP client backing :class:`AsyncEurostat`.
import requests
from wrapkit import http
from wrapkit.cli import run
from wrapkit.io import write_frame
from wrapkit.log import LOG_LEVELS, PlainFormatter, configure_logging, package_logger

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable, Iterator

    import pandas as pd
    import polars as pl

__all__ = [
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

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"

# Comext, Eurostat's detailed international trade database (datasets such as
# DS-045409, EU trade by CN8 product), is served from its own endpoint with the
# same JSON-stat API. Same host, so it shares the rate limit below.
COMEXT_BASE = (
    "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data"
)

# The package's own directory: a MissingCodesWarning skips the frames in it, so
# it points at the caller's line however deep the call chain is.
_PACKAGE_DIR = str(Path(__file__).parent)

# The containers a filter value may come in; anything else is one code.
_CODE_LISTS = (list, tuple, set, frozenset)

# At most this many unobserved codes per dimension are named in the warning.
_MAX_CODES_SHOWN = 10

# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI, see ``_configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("eurostat_client").setLevel("DEBUG")``.
_log = package_logger("eurostat_client")

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = LOG_LEVELS

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_eurostat_client_cli_handler"

# The User-Agent both clients send.
_USER_AGENT = "eurostat-client/1.0 (+public-data)"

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

# Columns of the default (wide-label) frame that hold a measurement rather than
# identify an observation; everything else except ``<dim>_label`` is the key.
_MEASURE_COLUMNS = ("value", "flag")
_LABEL_SUFFIX = "_label"

# The JSON-stat dimension whose code becomes the tidy ``unit`` column, and the
# time dimension's id when the payload carries no ``role`` block.
_UNIT_DIM = "unit"
_TIME_DIM = "time"

# Eurostat time codes: year, semester, quarter, month, ISO week and day, with
# or without the dash (``2022-Q3`` and ``2022Q3`` both occur).
_PERIOD_RE = re.compile(
    r"^(?P<year>\d{4})"
    r"(?:-?S(?P<semester>[12])"
    r"|-?Q(?P<quarter>[1-4])"
    r"|-?W(?P<week>\d{2})"
    r"|-?M?(?P<month>\d{2})(?:-(?P<day>\d{2}))?)?$"
)


class ExtractionPendingError(RuntimeError):
    """
    Eurostat is still preparing a big extraction after the polling timeout.

    The API answers a request it treats asynchronously with an
    ``ASYNCHRONOUS_RESPONSE`` warning (status 413) instead of data, and has no
    callback: the same request must be sent again later. The clients do so every
    ``async_poll_interval`` seconds; this is raised once ``async_timeout``
    seconds have passed without data. Sending the same request later picks up
    the prepared data.
    """


class MissingCodesWarning(UserWarning):
    """
    A requested code has no observation in the response.

    Eurostat does not reject a filter code it has no data for. The
    dissemination API drops an unknown code from the dimension's categories;
    Comext keeps it there, with its label, but sends no value for it. Either
    way the code is missing from the rows (and a request where every code is
    missing comes back empty) without an error. The clients compare each
    filtered dimension's requested codes with the observations they got and
    issue this warning, naming the codes, once per request.

    A code is named whether it is not a code of the dataset at all or a valid
    code with no data for the request (period and other filters): the API does
    not tell the two apart. The other codes' rows are returned as usual. To
    make it an error, ``warnings.simplefilter("error", MissingCodesWarning)``;
    to silence it, ``warnings.simplefilter("ignore", MissingCodesWarning)``.
    """


def build_session(
    user_agent: str = _USER_AGENT,
) -> requests.Session:
    """
    Build a ``requests`` session with the client's User-Agent.

    The session does not retry by itself: :class:`Eurostat` retries each
    request with ``wrapkit``'s :func:`~wrapkit.http.get_with_retries`, so every
    attempt waits on the rate limit and a server's ``Retry-After`` is honoured.

    Args:
        user_agent (str): The ``User-Agent`` header sent with every request.

    Returns:
        requests.Session: The configured session.
    """
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    return session


def _pending_warning(payload: object) -> str | None:
    """
    Return the API's "treated asynchronously" warning, if ``payload`` is one.

    Args:
        payload (object): A decoded JSON answer (or ``None`` when the body was
            not JSON).

    Returns:
        str | None: The warning's label, or ``None`` for any other answer.
    """
    if not isinstance(payload, dict):
        return None
    warning = payload.get("warning")
    if not isinstance(warning, dict):
        return None
    label = str(warning.get("label", ""))
    return label if label.startswith(_ASYNC_LABEL) else None


def _json_or_none(resp: requests.Response | httpx.Response) -> Any:  # ruff: ignore[any-type] - decoded JSON has no static type
    """
    Decode a response body as JSON, or return ``None`` when it is not JSON.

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
    Validate the polling settings for asynchronous answers.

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
    Build the message of :class:`ExtractionPendingError`.

    Args:
        dataset (str): The dataset code.
        label (str): The API's warning label.
        timeout (float): How long the client waited to poll, in seconds.

    Returns:
        str: The message.
    """
    return (
        f"Eurostat is still preparing {dataset} after {timeout:g} s ({label}). "
        "Send the same request again later, or raise async_timeout."
    )


class Eurostat:
    """
    Wrapper over the Eurostat dissemination API (JSON-stat).

    The API is public and needs no key. Every request goes through
    :meth:`dataset_json`, which adds ``format=JSON`` and the client language.
    Each attempt (retries and polls included) waits on a throttle that keeps
    to :data:`RATE_LIMIT`, shared with every other client in the process.

    Attributes:
        base (str): The dissemination API data endpoint, without trailing slash.
        session (requests.Session): The HTTP session used for every request.
        timeout (int): The per-request timeout in seconds.
        lang (str): The label language (``en``, ``fr`` or ``de``).
        throttle (wrapkit.http.Throttle): Spaces the requests.
        async_poll_interval (float): Seconds between two polls of an extraction
            Eurostat treats asynchronously.
        async_timeout (float): Most seconds to spend waiting between polls
            before raising :class:`ExtractionPendingError`.
    """

    # The async counterpart, also reachable as ``Eurostat.AsyncAPI`` (assigned
    # below the class definition of :class:`AsyncEurostat`).
    AsyncAPI: ClassVar[type[AsyncEurostat]]

    def __init__(  # ruff: ignore[too-many-arguments] - keyword-only rate and polling knobs
        self,
        base: str = BASE,
        session: requests.Session | None = None,
        timeout: int = 90,
        lang: str = "en",
        *,
        requests_per_second: float | None = None,
        async_poll_interval: float = _ASYNC_POLL_INTERVAL,
        async_timeout: float = _ASYNC_TIMEOUT,
    ) -> None:
        """
        Create a client.

        Args:
            base (str): The data endpoint URL; a trailing slash is stripped.
            session (requests.Session | None): A session to reuse; by default one
                is built with :func:`build_session`.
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
        """  # ruff: ignore[docstring-extraneous-exception] - raised by wrapkit.http.Throttle and _check_poll_args
        _check_poll_args(async_poll_interval, async_timeout)
        self.base = base.rstrip("/")
        self.session = session or build_session()
        self.timeout = timeout
        self.lang = lang
        self.throttle = http.Throttle(
            requests_per_second, _log, limit=RATE_LIMIT, key=_THROTTLE_KEY
        )
        self.async_poll_interval = async_poll_interval
        self.async_timeout = async_timeout

    @classmethod
    def comext(cls, **kwargs: Any) -> Self:
        """
        Create a client for Comext, Eurostat's international trade database.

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
        Fetch the raw JSON-stat payload for a dataset.

        ``filters`` maps a dimension to a code or a list of codes (sent as
        repeated query keys, e.g. ``{"geo": ["DE", "FR"]}``). ``extra`` passes
        through any other query parameter, such as ``sinceTimePeriod``,
        ``untilTimePeriod``, ``time`` or ``lang``.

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
            # The API needs no key, so the full query is safe to log. The
            # elapsed time includes any retry backoff and throttle wait.
            _log.debug("GET %s %s", dataset, params)
            started = time.monotonic()
            resp = http.get_with_retries(
                self.session,
                f"{self.base}/{dataset}",
                policy=_RETRY_POLICY,
                throttle=self.throttle,
                logger=_log,
                label=dataset,
                params=params,
                timeout=self.timeout,
            )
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
        resp.raise_for_status()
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
        Yield one tidy dict per observation, decoding every dimension.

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
        Return all observations as a list (see :meth:`iter_data`).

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
        Describe the dataset's dimensions, in order.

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
        Fetch a dataset into a pandas DataFrame, default or tidy shape.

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
        Return the observations as a pandas (or polars) DataFrame.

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
        Fetch several datasets, one :meth:`to_dataframe` call each.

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
        frames = {
            code: self._frame(code, filters, tidy=tidy, **kwargs)
            for code, filters in _dataset_items(datasets)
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
        Fetch a dataset and write it to a Parquet file in one step.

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
        Fetch only the observations missing from an already-extracted set.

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
        Incrementally update a CSV extract with new and revised observations.

        On the first run (the file does not exist yet) this writes the full
        extract and returns it. Later runs read the CSV, fetch the dataset
        again and upsert on the row key (see :meth:`new_observations`): new
        observations are appended, revised values and flags overwrite the old
        ones, and rows no longer in the fresh pull (e.g. outside a moving
        ``sinceTimePeriod`` window) are kept. If nothing changed, or the fresh
        pull has no observations, the file is left untouched (and not created
        on a first run).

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
        path = Path(path)
        fresh = self._frame(dataset, filters, **kwargs)
        return _update_csv(path, fresh)


def _query(
    lang: str, filters: dict[str, Any] | None, extra: dict[str, Any]
) -> dict[str, Any]:
    """
    Build the query parameters of a dataset request.

    Shared by the sync and async clients so both send identical queries:
    ``format=JSON`` and the label language, then the dimension filters, then
    any extra parameter (which may override ``lang``).

    Args:
        lang (str): The client's label language.
        filters (dict[str, Any] | None): Dimension filters.
        extra (dict[str, Any]): Further query parameters.

    Returns:
        dict[str, Any]: The query parameters.

    Raises:
        ValueError: If a filter or parameter is an empty list, which the HTTP
            layer would silently drop (fetching every category instead).
    """
    params: dict[str, Any] = {"format": "JSON", "lang": lang}
    if filters:
        params.update(filters)
    params.update(extra)
    for name, value in params.items():
        # requests and httpx send nothing for an empty list, so ``geo=[]`` would
        # silently become "every geo"; refuse it instead.
        if isinstance(value, _CODE_LISTS) and not value:
            msg = f"empty filter list for {name!r}; pass at least one code or omit it"
            raise ValueError(msg)
    return params


def _dimensions(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """
    Describe a JSON-stat payload's dimensions, in order.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.

    Returns:
        dict[str, dict[str, Any]]: ``{dim_id: {"label": ..., "categories":
        {code: label}}}``, categories in their API order.
    """
    out: dict[str, dict[str, Any]] = {}
    for dim_id in payload["id"]:
        dim = payload["dimension"][dim_id]
        cats = dim["category"]
        index: dict[str, int] = cats["index"]
        labels: dict[str, str] = cats.get("label", {})
        # Order categories by their position in the flattened array.
        ordered = sorted(index, key=index.__getitem__)
        out[dim_id] = {
            "label": dim.get("label", dim_id),
            "categories": {c: labels.get(c, c) for c in ordered},
        }
    return out


def _dataset_items(
    datasets: Mapping[str, dict[str, Any] | None] | Iterable[str],
) -> list[tuple[str, dict[str, Any] | None]]:
    """
    Normalise a multi-dataset request into ``(code, filters)`` pairs.

    Args:
        datasets (Mapping[str, dict[str, Any] | None] | Iterable[str]): Codes
            mapped to filters, or bare codes (no filters).

    Returns:
        list[tuple[str, dict[str, Any] | None]]: The pairs, in the order given.
    """
    if isinstance(datasets, Mapping):
        return list(datasets.items())
    return [(code, None) for code in datasets]


# --------------------------------------------------------------------------- #
# Tidy and polars output
# --------------------------------------------------------------------------- #


def _time_dim(payload: dict[str, Any]) -> str:
    """
    Return the id of a payload's time dimension.

    JSON-stat names it in ``role.time``; Eurostat calls it ``time``, which is the
    fallback when the payload has no ``role`` block.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.

    Returns:
        str: The time dimension's id.
    """
    role = payload.get("role") or {}
    times = role.get("time") or [_TIME_DIM]
    return str(times[0])


def _snake(name: str) -> str:
    """
    Turn a dimension id into a snake_case column name.

    Eurostat ids are already lower snake case (``nace_r2``, ``s_adj``); this
    only guards against camel case and stray characters.

    Args:
        name (str): The dimension id.

    Returns:
        str: The snake_case name.
    """
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return re.sub(r"[^0-9a-z]+", "_", spaced.lower()).strip("_")


def _period_start(code: object) -> datetime | None:
    """
    Parse a Eurostat time code into the start of its period.

    Handles years (``2022``), semesters (``2022-S2``), quarters (``2022-Q3``),
    months (``2022-03``, ``2022M03``), ISO weeks (``2022-W05``, the Monday) and
    days (``2022-03-15``).

    Args:
        code (object): The time code.

    Returns:
        datetime | None: The period's first instant, or ``None`` when the code
        is not recognised.
    """
    match = _PERIOD_RE.match(str(code).strip())
    if match is None:
        return None
    parts = match.groupdict()
    year = int(parts["year"])
    try:
        if parts["semester"]:
            return datetime(year, 6 * int(parts["semester"]) - 5, 1)  # ruff: ignore[call-datetime-without-tzinfo] - tz-naive by design
        if parts["quarter"]:
            return datetime(year, 3 * int(parts["quarter"]) - 2, 1)  # ruff: ignore[call-datetime-without-tzinfo] - tz-naive by design
        if parts["week"]:
            return datetime.fromisocalendar(year, int(parts["week"]), 1)
        month = int(parts["month"] or 1)
        day = int(parts["day"] or 1)
        return datetime(year, month, day)  # ruff: ignore[call-datetime-without-tzinfo] - tz-naive by design
    except ValueError:
        # A well-formed but impossible code (month 13, week 54) is no date.
        return None


def _to_tidy(
    rows: list[dict[str, Any]], dims: list[str], time_dim: str
) -> pd.DataFrame:
    """
    Build the tidy frame (``date``, dimensions, ``value``, ``unit``).

    Shared by the sync and async clients. See :meth:`Eurostat.to_dataframe` for
    the shape.

    Args:
        rows (list[dict[str, Any]]): Observations from :func:`_tidy` (codes).
        dims (list[str]): The payload's dimension ids, in order.
        time_dim (str): The time dimension's id (it becomes ``date``).

    Returns:
        pd.DataFrame: The tidy, sorted frame.

    Raises:
        ValueError: If a time code is not recognised: its ``date`` would be
            missing, and distinct periods would share one (NaT) key.
    """
    import pandas as pd

    dim_ids = [d for d in dims if d not in {time_dim, _UNIT_DIM}]
    names = [_snake(d) for d in dim_ids]
    starts = [_period_start(r.get(time_dim)) for r in rows]
    unknown = sorted(
        {
            str(r.get(time_dim))
            for r, start in zip(rows, starts, strict=True)
            if start is None
        }
    )
    if unknown:
        msg = (
            f"unrecognised time codes {', '.join(unknown[:5])} cannot be turned "
            "into dates; use the default shape (tidy=False), which keeps the codes"
        )
        raise ValueError(msg)
    dates = pd.Series(starts, dtype=object)
    data: dict[str, pd.Series] = {
        "date": pd.to_datetime(dates).astype("datetime64[ns]"),
    }
    for dim_id, name in zip(dim_ids, names, strict=True):
        data[name] = pd.Series([r.get(dim_id) for r in rows], dtype=pd.StringDtype())
    values = pd.Series([r.get("value") for r in rows], dtype=object)
    data["value"] = pd.to_numeric(values, errors="coerce").astype("float64")
    data["unit"] = pd.Series([r.get(_UNIT_DIM) for r in rows], dtype=pd.StringDtype())
    frame = pd.DataFrame(data)
    # Sorted by the series identity (dimensions, then unit), then time.
    return frame.sort_values([*names, "unit", "date"], kind="stable").reset_index(
        drop=True
    )


def _payload_frame(
    payload: dict[str, Any], *, tidy: bool, include_labels: bool
) -> pd.DataFrame:
    """
    Turn a JSON-stat payload into the default or the tidy DataFrame.

    A payload without observations gives an empty frame that still has its
    columns: in the default shape each dimension (and its ``_label`` column)
    as text and ``value`` as ``float64``; ``flag`` only appears when some
    observation carries one.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.
        tidy (bool): Build the tidy shape instead of the default one.
        include_labels (bool): Add ``<dim>_label`` columns (default shape).

    Returns:
        pd.DataFrame: One row per observation.

    Raises:
        ImportError: If pandas is not installed.
    """
    try:
        import pandas as pd  # Optional dependency, imported on demand.
    except ImportError as exc:  # pragma: no cover
        msg = "pandas is required for to_dataframe(); install the 'pandas' extra."
        raise ImportError(msg) from exc
    if tidy:
        rows = list(_tidy(payload, include_labels=False))
        return _to_tidy(rows, list(payload["id"]), _time_dim(payload))
    rows = list(_tidy(payload, include_labels=include_labels))
    if rows:
        return pd.DataFrame(rows)
    # No observations: keep the columns the rows would have had, so code such as
    # ``df["value"]`` works on an empty result too.
    columns: dict[str, pd.Series] = {}
    for dim_id in payload["id"]:
        columns[dim_id] = pd.Series(dtype=str)
        if include_labels:
            columns[f"{dim_id}{_LABEL_SUFFIX}"] = pd.Series(dtype=str)
    columns["value"] = pd.Series(dtype="float64")
    return pd.DataFrame(columns)


def _as_polars(frame: pd.DataFrame) -> pl.DataFrame:
    """
    Convert a pandas frame to polars, with a clear error if polars is missing.

    Args:
        frame (pd.DataFrame): The frame to convert.

    Returns:
        pl.DataFrame: The same data as a polars frame; an ``ImportError`` that
        names the ``polars`` extra if polars is not installed.
    """
    from wrapkit.frames import as_polars  # Imports pandas, so only on use.

    return as_polars(frame, "eurostat-client")


# --------------------------------------------------------------------------- #
# Incremental update (update_csv / new_observations)
# --------------------------------------------------------------------------- #


def _key_columns(frame: pd.DataFrame) -> list[str]:
    """
    Return the columns that identify an observation.

    Every column except the measurements (``value``, ``flag``) and the
    ``<dim>_label`` columns: in the default shape the dimension codes (with
    ``time`` and ``unit``), in the tidy shape ``date``, the dimensions and
    ``unit``. ``unit`` is a real JSON-stat dimension in Eurostat (one dataset
    can hold the same series in several units), so it is part of the key.

    Args:
        frame (pd.DataFrame): A fetched frame.

    Returns:
        list[str]: The key columns, in frame order.
    """
    return [
        str(c)
        for c in frame.columns
        if c not in _MEASURE_COLUMNS and not str(c).endswith(_LABEL_SUFFIX)
    ]


def _key_strings(series: pd.Series) -> pd.Series:
    """
    Render a column as comparable strings, ``""`` for a missing value.

    A CSV round trip changes dtypes (``"2020"`` comes back as an integer, a
    date as text, ``<NA>`` as ``NaN``), so keys are compared as text.

    Args:
        series (pd.Series): The column.

    Returns:
        pd.Series: The values as strings.
    """
    return series.astype(str).mask(series.isna(), "")


def _unchanged(current: pd.Series, previous: pd.Series) -> pd.Series:
    """
    Flag the positions where a measurement did not change.

    Numbers compare numerically (so ``10`` equals ``10.0`` after a CSV round
    trip), anything else as text; two missing values count as unchanged.

    Args:
        current (pd.Series): The freshly fetched values.
        previous (pd.Series): The stored values, aligned with ``current``.

    Returns:
        pd.Series: ``True`` where the value is unchanged.
    """
    import pandas as pd

    cur_num = pd.to_numeric(current, errors="coerce")
    prev_num = pd.to_numeric(previous, errors="coerce")
    numeric = (cur_num.notna() & prev_num.notna()).astype(bool)
    both_missing = (current.isna() & previous.isna()).astype(bool)
    same_number = numeric & (cur_num == prev_num).fillna(value=False).astype(bool)
    texts = (current.notna() & previous.notna()).astype(bool) & ~numeric
    same_text = texts & (_key_strings(current) == _key_strings(previous))
    return both_missing | same_number | same_text


def _read_existing(
    existing: pd.DataFrame | str | Path, fresh: pd.DataFrame
) -> pd.DataFrame:
    """
    Load a prior extract into a frame comparable with ``fresh``.

    A CSV is read as text (so codes such as ``"01"`` or ``"NA"`` survive), then
    the columns that are numeric or datetime in ``fresh`` are converted back. A
    DataFrame is copied; a missing file, a zero-byte one or one without any
    columns (only blank lines) counts as an empty extract.

    Args:
        existing (pd.DataFrame | str | Path): The prior extract or a CSV path.
        fresh (pd.DataFrame): The freshly fetched frame (its dtypes guide the
            conversion).

    Returns:
        pd.DataFrame: The prior extract.
    """
    import pandas as pd

    if not isinstance(existing, (str, Path)):
        return existing.copy()
    path = Path(existing)
    if not path.exists() or path.stat().st_size == 0:
        return fresh.iloc[0:0]
    try:
        frame = pd.read_csv(path, dtype=str, keep_default_na=False, na_values=[""])
    except pd.errors.EmptyDataError:
        # No columns at all (e.g. the blank line an empty first pull used to
        # write).
        return fresh.iloc[0:0]
    for col in fresh.columns:
        if col not in frame.columns:
            continue
        if pd.api.types.is_datetime64_any_dtype(fresh[col]):
            frame[col] = pd.to_datetime(frame[col]).astype("datetime64[ns]")
        elif pd.api.types.is_numeric_dtype(fresh[col]):
            frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame


def _select_new(
    fresh: pd.DataFrame,
    existing: pd.DataFrame,
    key_cols: list[str],
    *,
    include_revisions: bool = True,
) -> pd.DataFrame:
    """
    Return the rows of ``fresh`` that are new (or revised) versus ``existing``.

    A fresh row is new when its key is absent from ``existing``; with
    ``include_revisions`` it is also selected when its key exists but a
    measurement (``value``, ``flag``) differs.

    Args:
        fresh (pd.DataFrame): The freshly fetched frame.
        existing (pd.DataFrame): The prior extract.
        key_cols (list[str]): The identifying columns.
        include_revisions (bool): Also select revised rows.

    Returns:
        pd.DataFrame: The selected rows of ``fresh`` (fresh index dropped).
    """
    import pandas as pd

    fresh = fresh.reset_index(drop=True)
    # An empty pull (e.g. polling before new data exists) has nothing new.
    if fresh.empty:
        return fresh
    # No history, or a prior extract of another shape: everything is new.
    if existing.empty or any(c not in existing.columns for c in key_cols):
        return fresh
    # A measure missing on one side (``flag`` disappears once no observation
    # is flagged any more) compares as all-missing there.
    measures = [c for c in _MEASURE_COLUMNS if c in fresh or c in existing]
    left = pd.DataFrame({c: _key_strings(fresh[c]) for c in key_cols})
    prior = existing.reset_index(drop=True)
    right = pd.DataFrame({c: _key_strings(prior[c]) for c in key_cols})
    for col in measures:
        right[f"_prev_{col}"] = prior.get(col)
    right = right.drop_duplicates(subset=key_cols, keep="last")
    # A left join keeps fresh's row order and count (the right side is unique).
    merged = left.merge(right, on=key_cols, how="left", indicator=True)
    matched = (merged["_merge"] == "both").to_numpy(dtype=bool)
    selected = ~matched
    if include_revisions:
        for col in measures:
            current = (
                fresh[col]
                if col in fresh
                else pd.Series(None, index=fresh.index, dtype=object)
            )
            same = _unchanged(current, merged[f"_prev_{col}"])
            selected |= matched & ~same.to_numpy(dtype=bool)
    return fresh[selected].reset_index(drop=True)


def _upsert(
    existing: pd.DataFrame, fresh: pd.DataFrame, key_cols: list[str]
) -> pd.DataFrame:
    """
    Merge a fresh pull into a prior extract, fresh rows winning on a key clash.

    History absent from ``fresh`` is kept. The result is sorted by the key
    (with ``date`` last, so each series reads in time order).

    Args:
        existing (pd.DataFrame): The prior extract.
        fresh (pd.DataFrame): The freshly fetched frame.
        key_cols (list[str]): The identifying columns.

    Returns:
        pd.DataFrame: The combined extract.
    """
    import pandas as pd

    frames = [f for f in (existing, fresh) if not f.empty]
    combined = pd.concat(frames, ignore_index=True)
    keys = pd.DataFrame({c: _key_strings(combined[c]) for c in key_cols})
    keep = ~keys.duplicated(subset=key_cols, keep="last").to_numpy(dtype=bool)
    combined, keys = combined[keep], keys[keep]
    # Sort on the text keys: a column can mix the CSV's text and fresh numbers.
    order = [c for c in key_cols if c != "date"] + [c for c in key_cols if c == "date"]
    index = keys.sort_values(order, kind="stable").index
    return combined.loc[index].reset_index(drop=True)


def _update_csv(path: Path, fresh: pd.DataFrame) -> pd.DataFrame:
    """
    Create or upsert a CSV extract from a fresh pull (see ``update_csv``).

    Args:
        path (Path): The CSV to create or update.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        pd.DataFrame: The new or revised rows (all of ``fresh`` on the first
        run); empty when the file was already up to date or the pull was empty.
    """
    # An empty pull adds nothing: leave the file as it is (or unwritten, so a
    # first run does not store an extract without rows).
    if fresh.empty:
        _log.info("The fresh pull is empty; %s left as it is", path)
        return fresh
    # First run: nothing on disk yet (or an empty file), so write the whole
    # extract.
    if not path.exists() or path.stat().st_size == 0:
        fresh.to_csv(path, index=False)
        _log.info("Created %s with %d rows", path, len(fresh))
        return fresh
    existing = _read_existing(path, fresh)
    key_cols = _key_columns(fresh)
    changed = _select_new(fresh, existing, key_cols)
    if changed.empty:
        _log.info("%s is already up to date", path)
        return changed
    combined = _upsert(existing, fresh, key_cols)
    combined.to_csv(path, index=False)
    _log.info(
        "Upserted %d new/revised rows into %s (%d rows total)",
        len(changed),
        path,
        len(combined),
    )
    return changed


def _tidy(payload: dict[str, Any], *, include_labels: bool) -> Iterator[dict[str, Any]]:
    """
    Unravel a JSON-stat payload into tidy observation dicts.

    JSON-stat stores values in one array flattened row-major over the
    dimensions listed in ``id`` (sizes in ``size``); ``value`` is either a dict
    keyed by the flat index as a string, or a list. The flat index is converted
    back to each dimension's category position using the row-major strides.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.
        include_labels (bool): Add a ``<dim>_label`` field next to each code.

    Yields:
        dict[str, Any]: One observation per non-null value.
    """
    ids: list[str] = payload["id"]
    sizes: list[int] = payload["size"]
    strides = _strides(sizes)
    # Position -> code for each dimension.
    pos_to_code: dict[str, dict[int, str]] = {}
    labels_of: dict[str, dict[str, str]] = {}
    for dim_id in ids:
        cats = payload["dimension"][dim_id]["category"]
        pos_to_code[dim_id] = {p: c for c, p in cats["index"].items()}
        labels_of[dim_id] = cats.get("label", {})

    status: dict[Any, Any] = payload.get("status", {}) or {}
    for key, val in _value_items(payload):
        if val is None:
            continue
        flat = int(key)
        row: dict[str, Any] = {}
        for j, dim_id in enumerate(ids):
            pos = (flat // strides[j]) % sizes[j]
            code = pos_to_code[dim_id][pos]
            row[dim_id] = code
            if include_labels:
                row[f"{dim_id}_label"] = labels_of[dim_id].get(code, code)
        row["value"] = val
        flag = status.get(str(flat)) or status.get(key)
        if flag:
            row["flag"] = flag
        yield row


def _strides(sizes: list[int]) -> list[int]:
    """
    Return the strides of a row-major array with the given dimension sizes.

    Args:
        sizes (list[int]): The number of categories of each dimension, in order.

    Returns:
        list[int]: How far the flat index moves per step of each dimension.
    """
    return [prod(sizes[j + 1 :]) for j in range(len(sizes))]


def _value_items(payload: dict[str, Any]) -> Iterable[tuple[Any, Any]]:
    """
    Return a payload's ``(flat index, value)`` pairs, null cells included.

    JSON-stat sends ``value`` either as a dict keyed by the flat index (as a
    string) or as a list.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.

    Returns:
        Iterable[tuple[Any, Any]]: The pairs, in the payload's order.
    """
    values = payload.get("value", {})
    return values.items() if isinstance(values, dict) else enumerate(values)


# --------------------------------------------------------------------------- #
# Requested codes without observations (MissingCodesWarning)
# --------------------------------------------------------------------------- #


def _requested_codes(
    ids: list[str], params: Mapping[str, Any]
) -> dict[int, dict[str, str]]:
    """
    Collect the filter codes sent for each of a payload's dimensions.

    A query parameter is a filter when it is named after a dimension (compared
    case-insensitively, as the API does); ``format``, ``lang``,
    ``sinceTimePeriod`` and the like are not. Codes are compared
    case-insensitively too: the API accepts ``ae`` and answers with ``AE``.

    Args:
        ids (list[str]): The payload's dimension ids, in order.
        params (Mapping[str, Any]): The query parameters that were sent.

    Returns:
        dict[int, dict[str, str]]: For each filtered dimension's position, its
        codes as ``{casefolded: as requested}``, in request order.
    """
    position = {dim_id.casefold(): j for j, dim_id in enumerate(ids)}
    wanted: dict[int, dict[str, str]] = {}
    for name, value in params.items():
        j = position.get(str(name).casefold())
        if j is None:
            continue
        # A number is a code too (Fire reads ``--flow 1`` as the int 1).
        codes = value if isinstance(value, _CODE_LISTS) else [value]
        wanted.setdefault(j, {}).update({str(c).casefold(): str(c) for c in codes})
    return wanted


def _unobserved(
    payload: dict[str, Any], wanted: dict[int, dict[str, str]]
) -> dict[int, set[str]]:
    """
    Find which requested codes the payload lists but has no value for.

    Scans the values once, ticking off the category positions of the requested
    codes, and stops as soon as every one has a value, so a request whose
    codes all have data costs a few steps.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.
        wanted (dict[int, dict[str, str]]): From :func:`_requested_codes`.

    Returns:
        dict[int, set[str]]: For each filtered dimension's position, the
        casefolded codes it lists in its categories that have no value.
    """
    ids: list[str] = payload["id"]
    sizes: list[int] = payload["size"]
    strides = _strides(sizes)
    pending: dict[int, dict[int, str]] = {}
    for j, codes in wanted.items():
        index: dict[str, int] = payload["dimension"][ids[j]]["category"]["index"]
        pending[j] = {
            p: c.casefold() for c, p in index.items() if c.casefold() in codes
        }
    for key, val in _value_items(payload):
        if not any(pending.values()):
            break
        if val is None:
            continue
        flat = int(key)
        for j, left in pending.items():
            left.pop((flat // strides[j]) % sizes[j], None)
    return {j: set(left.values()) for j, left in pending.items()}


def _missing_codes(
    payload: dict[str, Any], params: Mapping[str, Any]
) -> dict[str, list[str]]:
    """
    Return the requested codes that have no observation in a payload.

    A code is missing when the dimension's categories do not list it (the
    dissemination API drops codes it does not know) or list it without any
    value (Comext keeps them, with labels).

    Args:
        payload (dict[str, Any]): The JSON-stat payload.
        params (Mapping[str, Any]): The query parameters that were sent.

    Returns:
        dict[str, list[str]]: The missing codes as requested, by dimension id,
        in request order; empty when every requested code has an observation.
    """
    ids: list[str] = payload.get("id") or []
    wanted = _requested_codes(ids, params)
    if not wanted:
        return {}
    unobserved = _unobserved(payload, wanted)
    missing: dict[str, list[str]] = {}
    for j, codes in wanted.items():
        index: dict[str, int] = payload["dimension"][ids[j]]["category"]["index"]
        listed = {c.casefold() for c in index}
        gone = [
            code
            for folded, code in codes.items()
            if folded not in listed or folded in unobserved[j]
        ]
        if gone:
            missing[ids[j]] = gone
    return missing


def _missing_message(
    dataset: str, missing: dict[str, list[str]], *, empty: bool
) -> str:
    """
    Build the text of a :class:`MissingCodesWarning`.

    Args:
        dataset (str): The dataset code.
        missing (dict[str, list[str]]): From :func:`_missing_codes`.
        empty (bool): The response has no observation at all, so every
            requested code is missing and no single one can be blamed.

    Returns:
        str: The message, naming at most ``_MAX_CODES_SHOWN`` codes per
        dimension.
    """
    parts = []
    for dim_id, codes in missing.items():
        shown = ", ".join(codes[:_MAX_CODES_SHOWN])
        more = len(codes) - _MAX_CODES_SHOWN
        parts.append(f"{dim_id} {shown}" + (f" and {more} more" if more > 0 else ""))
    listed = "; ".join(parts)
    if empty:
        return (
            f"{dataset}: the request matched no observations ({listed}). A code "
            "may not belong to this dataset, or this combination has no data for "
            "the requested period."
        )
    return (
        f"{dataset}: no observations for {listed}. Each is either not a code of "
        "this dataset or has no data for this request (period and other "
        "filters); the other codes' rows are returned as usual."
    )


def _warn_missing(
    dataset: str, payload: dict[str, Any], params: Mapping[str, Any]
) -> None:
    """
    Issue a :class:`MissingCodesWarning` if requested codes have no data.

    The warning skips this package's frames, so it points at the caller's line.

    Args:
        dataset (str): The dataset code.
        payload (dict[str, Any]): The JSON-stat payload.
        params (Mapping[str, Any]): The query parameters that were sent.
    """
    missing = _missing_codes(payload, params)
    if not missing:
        return
    empty = all(val is None for _, val in _value_items(payload))
    warnings.warn(
        _missing_message(dataset, missing, empty=empty),
        MissingCodesWarning,
        skip_file_prefixes=(_PACKAGE_DIR,),
    )


# --------------------------------------------------------------------------- #
# Async client
# --------------------------------------------------------------------------- #


class AsyncEurostat:
    """
    Async counterpart of :class:`Eurostat`, backed by ``httpx.AsyncClient``.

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
    lines.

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
        throttle (wrapkit.http.AsyncThrottle): Spaces the requests.
        async_poll_interval (float): Seconds between two polls of an extraction
            Eurostat treats asynchronously.
        async_timeout (float): Most seconds to spend waiting between polls
            before raising :class:`ExtractionPendingError`.
    """

    def __init__(  # ruff: ignore[too-many-arguments] - mirrors Eurostat's constructor plus keyword-only async knobs
        self,
        base: str = BASE,
        client: httpx.AsyncClient | None = None,
        timeout: float = 90,
        lang: str = "en",
        *,
        max_concurrency: int = _DEFAULT_CONCURRENCY,
        user_agent: str = _USER_AGENT,
        requests_per_second: float | None = None,
        async_poll_interval: float = _ASYNC_POLL_INTERVAL,
        async_timeout: float = _ASYNC_TIMEOUT,
    ) -> None:
        """
        Create an async client.

        Args:
            base (str): The data endpoint URL; a trailing slash is stripped.
            client (httpx.AsyncClient | None): A client to reuse (never closed
                by this object); by default one is created on first use and
                closed by :meth:`aclose`.
            timeout (float): The per-request timeout in seconds.
            lang (str): The label language sent as the ``lang`` parameter.
            max_concurrency (int): The most requests in flight at once.
            user_agent (str): The ``User-Agent`` of a client created here.
            requests_per_second (float | None): As for :class:`Eurostat`: only
                slower than :data:`RATE_LIMIT`; ``None`` means the limit.
            async_poll_interval (float): As for :class:`Eurostat`.
            async_timeout (float): As for :class:`Eurostat`.

        Raises:
            ValueError: If ``max_concurrency`` is not positive, or the polling
                settings are not positive.
            wrapkit.http.RateLimitError: If ``requests_per_second`` is faster
                than :data:`RATE_LIMIT`.
        """  # ruff: ignore[docstring-extraneous-exception] - RateLimitError is raised by wrapkit.http.AsyncThrottle
        if max_concurrency < 1:
            msg = f"max_concurrency must be at least 1, got {max_concurrency}."
            raise ValueError(msg)
        _check_poll_args(async_poll_interval, async_timeout)
        self.throttle = http.AsyncThrottle(
            requests_per_second, _log, limit=RATE_LIMIT, key=_THROTTLE_KEY
        )
        self.async_poll_interval = async_poll_interval
        self.async_timeout = async_timeout
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.lang = lang
        self.max_concurrency = max_concurrency
        self._user_agent = user_agent
        # A caller-supplied client is never closed by us; a lazily created one is.
        self._client = client
        self._owns_client = client is None
        self._semaphore = asyncio.Semaphore(max_concurrency)

    @classmethod
    def comext(cls, **kwargs: Any) -> Self:
        """
        Create an async client for Comext (async :meth:`Eurostat.comext`).

        Args:
            **kwargs (Any): Any constructor argument except ``base``.

        Returns:
            Self: An async client whose ``base`` is :data:`COMEXT_BASE`.
        """
        return cls(base=COMEXT_BASE, **kwargs)

    async def __aenter__(self) -> AsyncEurostat:  # ruff: ignore[non-self-return-type] - concrete class is fine
        """
        Enter the async context.

        Returns:
            AsyncEurostat: This client, unchanged.
        """
        return self

    async def __aexit__(self, *_exc: object) -> None:
        """Close the owned HTTP client when leaving the context."""
        await self.aclose()

    async def aclose(self) -> None:
        """Close the underlying HTTP client if this instance created it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _http(self) -> httpx.AsyncClient:
        """
        Return the HTTP client, creating (and owning) one on first use.

        Returns:
            httpx.AsyncClient: The client every request goes through.
        """
        if self._client is None:
            self._client = httpx.AsyncClient(headers={"User-Agent": self._user_agent})
            self._owns_client = True
        return self._client

    async def dataset_json(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, Any]:
        """
        Fetch the raw JSON-stat payload (async :meth:`Eurostat.dataset_json`).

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
            # The slot is held for one fetch (with its retries), not while
            # waiting to poll again.
            async with self._semaphore:
                _log.debug("GET %s %s", dataset, params)
                started = time.monotonic()
                resp = await http.aget_with_retries(
                    self._http(),
                    f"{self.base}/{dataset}",
                    policy=_RETRY_POLICY,
                    throttle=self.throttle,
                    logger=_log,
                    label=dataset,
                    params=params,
                    timeout=self.timeout,
                )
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
        resp.raise_for_status()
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
        Yield one tidy dict per observation (async :meth:`Eurostat.iter_data`).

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
        Return all observations as a list (async :meth:`Eurostat.data`).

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
        Describe the dataset's dimensions (async :meth:`Eurostat.dimensions`).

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
        Fetch a dataset into a pandas DataFrame (async :meth:`Eurostat._frame`).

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
        Return the observations as a DataFrame (async :meth:`Eurostat.to_dataframe`).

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
        Fetch several datasets concurrently (async :meth:`Eurostat.to_dataframes`).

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
        items = _dataset_items(datasets)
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


# --------------------------------------------------------------------------- #
# Command-line interface
# --------------------------------------------------------------------------- #


# The log file's formatter: tracebacks are always written without color.
_PlainFormatter = PlainFormatter


def _configure_logging(level: str = "WARNING", log_file: str | None = None) -> None:
    """
    Attach the CLI's console (and optional file) handlers to the package logger.

    Only the command line calls this; the library itself never configures
    logging. The console handler writes colored records to stderr, so stdout
    keeps only the command's output and can still be piped. The file handler,
    when requested, appends every record down to DEBUG with full timestamps,
    whatever the console level. Calling it again replaces the handlers it added
    earlier rather than stacking duplicates.

    Args:
        level (str): Console threshold, one of ``DEBUG``, ``INFO``, ``WARNING``
            or ``ERROR`` (case-insensitive).
        log_file (str | None): Path of a log file to append to, or ``None`` for
            console logging only.

    Raises:
        ValueError: If ``level`` is not one of the accepted names.
    """
    # Validated here as well: Fire passes a numeric level (``--log-level 10``) as
    # an int, which this message reports as given rather than failing on .upper().
    name = str(level).upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    configure_logging(_log, name, log_file, flag=_CLI_HANDLER_FLAG)


class _Cli:
    """
    Command-line facade over :class:`Eurostat`, exposed through python-fire.

    python-fire turns each method into a subcommand. Dimension filters and other
    query parameters are passed as flags (``--geo DE --freq Q``); a list of codes
    is written as ``--geo '[DE,FR]'``. Methods return JSON or plain text.

    The constructor's parameters become global flags, accepted with any
    command: ``--lang``, ``--log-level``, ``--log-file`` and ``--comext``.
    """

    def __init__(
        self,
        lang: str = "en",
        log_level: str = "WARNING",
        log_file: str | None = None,
        *,
        comext: bool = False,
    ) -> None:
        """
        Set up CLI logging and the default client.

        Tests replace ``_es`` with a stubbed client.

        Args:
            lang (str): The label language (``en``, ``fr`` or ``de``).
            log_level (str): Console log threshold: ``DEBUG``, ``INFO``,
                ``WARNING`` (default, quiet) or ``ERROR``. Log lines go to
                stderr, so command output on stdout stays clean.
            log_file (str | None): Append a full DEBUG log with timestamps to
                this file.
            comext (bool): Query Comext (:data:`COMEXT_BASE`), the
                international trade database, instead of the main API.
        """
        _configure_logging(log_level, str(log_file) if log_file else None)
        self._es = Eurostat.comext(lang=lang) if comext else Eurostat(lang=lang)

    def data(
        self,
        dataset: str,
        *,
        limit: int | None = None,
        labels: bool = True,
        tidy: bool = False,
        **params: Any,
    ) -> str:
        """
        Print a dataset's observations as JSON (or, with ``--tidy``, a table).

        Args:
            dataset (str): The Eurostat dataset code, e.g. ``iww_go_qnave``.
            limit (int | None): Print only the first ``limit`` observations.
            labels (bool): Include a ``<dim>_label`` field next to each code.
            tidy (bool): Print the tidy table (``date``, dimension columns,
                ``value``, ``unit``) instead of JSON rows; ``labels`` is ignored.
            **params (Any): Dimension filters and query parameters
                (e.g. ``--geo DE --sinceTimePeriod 2020``).

        Returns:
            str: The observations as a JSON array, or the tidy table as text.
        """
        if tidy:
            # Annotated: with **params mypy cannot pick the as_polars overload.
            frame: pd.DataFrame = self._es.to_dataframe(
                dataset, None, tidy=True, **params
            )
            if limit is not None:
                frame = frame.head(limit)
            return frame.to_string(index=False)
        rows = self._es.data(dataset, None, include_labels=labels, **params)
        if limit is not None:
            rows = rows[:limit]
        return json.dumps(rows, indent=2, ensure_ascii=False)

    def dimensions(self, dataset: str, **params: Any) -> str:
        """
        Print a dataset's dimensions with their number of categories.

        Args:
            dataset (str): The Eurostat dataset code.
            **params (Any): Dimension filters to keep the request small.

        Returns:
            str: One line per dimension: ``id (label): N categories``.
        """
        dims = self._es.dimensions(dataset, None, **params)
        return "\n".join(
            f"{dim} ({meta['label']}): {len(meta['categories'])} categories"
            for dim, meta in dims.items()
        )

    def categories(self, dataset: str, dimension: str, **params: Any) -> str:
        """
        Print one dimension's ``code -> label`` map as JSON.

        Args:
            dataset (str): The Eurostat dataset code.
            dimension (str): The dimension id, e.g. ``geo``.
            **params (Any): Dimension filters to keep the request small.

        Returns:
            str: The categories as a JSON object.

        Raises:
            ValueError: If the dataset has no such dimension.
        """
        dims = self._es.dimensions(dataset, None, **params)
        if dimension not in dims:
            msg = f"unknown dimension {dimension!r}; available: {', '.join(dims)}"
            raise ValueError(msg)
        return json.dumps(dims[dimension]["categories"], indent=2, ensure_ascii=False)

    def raw(self, dataset: str, **params: Any) -> str:
        """
        Print the raw JSON-stat payload.

        Args:
            dataset (str): The Eurostat dataset code.
            **params (Any): Dimension filters and query parameters.

        Returns:
            str: The payload as JSON.
        """
        return json.dumps(
            self._es.dataset_json(dataset, None, **params), indent=2, ensure_ascii=False
        )

    def to_parquet(
        self,
        path: str,
        dataset: str,
        *,
        labels: bool = True,
        tidy: bool = False,
        **params: Any,
    ) -> str:
        """
        Write a dataset to a Parquet file and report where it went.

        Args:
            path (str): Destination ``.parquet`` path.
            dataset (str): The Eurostat dataset code.
            labels (bool): Include ``<dim>_label`` columns (default shape).
            tidy (bool): Write the tidy shape.
            **params (Any): Dimension filters and query parameters.

        Returns:
            str: A status line naming the file written.
        """
        written = self._es.to_parquet(
            str(path), dataset, None, tidy=tidy, include_labels=labels, **params
        )
        return f"Wrote {written}"

    def update_csv(
        self,
        path: str,
        dataset: str,
        *,
        labels: bool = True,
        tidy: bool = False,
        **params: Any,
    ) -> str:
        """
        Create or incrementally update a CSV extract and report the row count.

        Args:
            path (str): The CSV to create or update.
            dataset (str): The Eurostat dataset code.
            labels (bool): Include ``<dim>_label`` columns (default shape).
            tidy (bool): Keep the extract in the tidy shape.
            **params (Any): Dimension filters and query parameters.

        Returns:
            str: A status line with the number of rows added or revised.
        """
        changed = self._es.update_csv(
            str(path), dataset, None, tidy=tidy, include_labels=labels, **params
        )
        return f"Wrote {len(changed):,} new/revised rows -> {path}"


# Python's own warning printer, which the CLI keeps for every other warning.
_SHOW_WARNING = warnings.showwarning


def _cli_showwarning(  # ruff: ignore[too-many-arguments, too-many-positional-arguments] - the signature of warnings.showwarning
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: TextIO | None = None,
    line: str | None = None,
) -> None:
    """
    Show a warning on the command line.

    A :class:`MissingCodesWarning` becomes a WARNING record of the package
    logger, so it reads like the CLI's other log lines (instead of quoting a
    line inside Fire) and reaches ``--log-file``. Other warnings are printed as
    Python prints them.

    Args:
        message (Warning | str): The warning.
        category (type[Warning]): Its class.
        filename (str): The file it is attributed to.
        lineno (int): The line it is attributed to.
        file (TextIO | None): Where Python would print it.
        line (str | None): The source line Python would quote.
    """
    if issubclass(category, MissingCodesWarning):
        _log.warning("%s", message)
        return
    _SHOW_WARNING(message, category, filename, lineno, file, line)


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    For example::

        eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
        eurostat-client dimensions tran_hv_frmod --geo DE
        eurostat-client categories tran_hv_frmod geo --geo DE
        eurostat-client data sts_inpr_m --geo DE --nace_r2 C --tidy
        eurostat-client update-csv inpr.csv sts_inpr_m --geo DE --tidy
        eurostat-client --comext data DS-045409 --reporter EU --partner AE \
            --product 27101999 --flow 1 --freq M --sinceTimePeriod 2025-01

    An expected error (HTTP failure, unknown dimension) prints a one-line
    ``Error: ...`` on stderr and exits with code 1; the traceback goes to the
    log (shown with ``--log-level DEBUG`` and always written to ``--log-file``).
    A bare ``--tidy``, ``--labels`` or ``--comext`` works before or after other
    arguments. A :class:`MissingCodesWarning` is logged at WARNING (shown on
    stderr and kept in ``--log-file``); under ``-W error`` it is an expected
    error like the others.
    """
    with warnings.catch_warnings():
        # Restored on exit, so only this run's warnings are rerouted. Assigning
        # warnings.showwarning is the documented way to replace it; ty reads
        # the module function as a fixed declaration (mypy accepts it).
        warnings.showwarning = _cli_showwarning  # ty: ignore[invalid-assignment]
        run(
            _Cli,
            name="eurostat-client",
            logger=_log,
            expected=(
                requests.RequestException,
                ValueError,
                KeyError,
                MissingCodesWarning,
            ),
            bool_flags=("tidy", "labels", "comext"),
        )


if __name__ == "__main__":
    main()
