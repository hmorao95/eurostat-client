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

Dependencies: requests (required); pandas (optional, for ``to_dataframe()``).

Example:
    .. code-block:: python

        from eurostat_client import Eurostat

        es = Eurostat()
        rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
        dims = es.dimensions("iww_go_qnave")
        df = es.to_dataframe("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C"})
"""

from __future__ import annotations

import json
import logging  # Reports requests and fetch summaries.
import sys
import time  # Times each request for the debug log.
from math import prod
from typing import TYPE_CHECKING, Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    import pandas as pd

__all__ = ["BASE", "Eurostat", "build_session", "main"]

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"

# The package logger. As a library it only emits records; the NullHandler keeps
# them silent until an application (or the CLI, see ``_configure_logging``)
# attaches a handler, e.g. ``logging.getLogger("eurostat_client").setLevel("DEBUG")``.
_log = logging.getLogger("eurostat_client")
_log.addHandler(logging.NullHandler())

# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR")

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_eurostat_client_cli_handler"


def build_session(
    user_agent: str = "eurostat-client/1.0 (+public-data)",
) -> requests.Session:
    """
    Build a ``requests`` session with a User-Agent and automatic retries.

    Transient failures (HTTP 429 and 5xx) on ``GET`` requests are retried up to
    five times with exponential backoff, for both ``https://`` and ``http://``.

    Args:
        user_agent (str): The ``User-Agent`` header sent with every request.

    Returns:
        requests.Session: The configured session.
    """
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    retry = Retry(
        total=5,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class Eurostat:
    """
    Wrapper over the Eurostat dissemination API (JSON-stat).

    The API is public and needs no key. Every request goes through
    :meth:`dataset_json`, which adds ``format=JSON`` and the client language.

    Attributes:
        base (str): The dissemination API data endpoint, without trailing slash.
        session (requests.Session): The HTTP session used for every request.
        timeout (int): The per-request timeout in seconds.
        lang (str): The label language (``en``, ``fr`` or ``de``).
    """

    def __init__(
        self,
        base: str = BASE,
        session: requests.Session | None = None,
        timeout: int = 90,
        lang: str = "en",
    ) -> None:
        """
        Create a client.

        Args:
            base (str): The data endpoint URL; a trailing slash is stripped.
            session (requests.Session | None): A session to reuse; by default one
                is built with :func:`build_session`.
            timeout (int): The per-request timeout in seconds.
            lang (str): The label language sent as the ``lang`` parameter.
        """
        self.base = base.rstrip("/")
        self.session = session or build_session()
        self.timeout = timeout
        self.lang = lang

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

        Args:
            dataset (str): The Eurostat dataset code, e.g. ``iww_go_qnave``.
            filters (dict[str, Any] | None): Dimension filters.
            **extra (Any): Further query parameters.

        Returns:
            dict[str, Any]: The decoded JSON-stat payload.
        """
        params: dict[str, Any] = {"format": "JSON", "lang": self.lang}
        if filters:
            params.update(filters)
        params.update(extra)
        # The API needs no key, so the full query is safe to log. Retries of
        # transient errors happen inside the session's adapter (``urllib3`` logs
        # them on its own loggers), so the elapsed time includes any backoff.
        _log.debug("GET %s %s", dataset, params)
        started = time.monotonic()
        resp = self.session.get(
            f"{self.base}/{dataset}", params=params, timeout=self.timeout
        )
        _log.debug(
            "HTTP %s for %s in %.2fs",
            resp.status_code,
            dataset,
            time.monotonic() - started,
        )
        # Raises requests.HTTPError for 4xx/5xx responses.
        resp.raise_for_status()
        payload: dict[str, Any] = resp.json()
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
        payload = self.dataset_json(dataset, filters, **extra)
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

    # ---- optional pandas ----------------------------------------------

    def to_dataframe(
        self, dataset: str, filters: dict[str, Any] | None = None, **kwargs: Any
    ) -> pd.DataFrame:
        """
        Return the observations as a pandas DataFrame.

        Args:
            dataset (str): The Eurostat dataset code.
            filters (dict[str, Any] | None): Dimension filters.
            **kwargs (Any): ``include_labels`` and further query parameters.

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
        return pd.DataFrame(self.data(dataset, filters, **kwargs))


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
    # Strides for a row-major flattened array.
    strides = [prod(sizes[j + 1 :]) for j in range(len(sizes))]
    # Position -> code for each dimension.
    pos_to_code: dict[str, dict[int, str]] = {}
    labels_of: dict[str, dict[str, str]] = {}
    for dim_id in ids:
        cats = payload["dimension"][dim_id]["category"]
        pos_to_code[dim_id] = {p: c for c, p in cats["index"].items()}
        labels_of[dim_id] = cats.get("label", {})

    values = payload.get("value", {})
    status: dict[Any, Any] = payload.get("status", {}) or {}
    items: Iterable[tuple[Any, Any]] = (
        values.items() if isinstance(values, dict) else enumerate(values)
    )
    for key, val in items:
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


# --------------------------------------------------------------------------- #
# Command-line interface
# --------------------------------------------------------------------------- #


class _PlainFormatter(logging.Formatter):
    """
    A file formatter that always renders tracebacks without color.

    ``logging`` caches a record's formatted traceback in ``exc_text`` for the
    next handler. The colored console formatter (on Python 3.13+) renders it
    with ANSI color codes, which would then leak into the log file; this
    formatter ignores the cache and formats the traceback itself.
    """

    def format(self, record: logging.LogRecord) -> str:
        """
        Format a record, re-rendering any traceback as plain text.

        Args:
            record (logging.LogRecord): The record to format.

        Returns:
            str: The formatted line(s).
        """
        cached, record.exc_text = record.exc_text, None
        try:
            return super().format(record)
        finally:
            record.exc_text = cached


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
    # Imported lazily, like fire: only the CLI needs colored output.
    import colorlog

    name = str(level).upper()
    if name not in _LOG_LEVELS:
        msg = f"log_level must be one of {', '.join(_LOG_LEVELS)}, got {level!r}."
        raise ValueError(msg)
    console_level = getattr(logging, name)

    # Drop the handlers a previous call installed, keep anything else.
    for handler in list(_log.handlers):
        if getattr(handler, _CLI_HANDLER_FLAG, False):
            _log.removeHandler(handler)
            handler.close()

    console = colorlog.StreamHandler(sys.stderr)
    console.setLevel(console_level)
    console.setFormatter(
        colorlog.ColoredFormatter(
            "%(log_color)s%(asctime)s - %(levelname)s%(reset)s %(message)s",
            datefmt="%H:%M:%S",
            log_colors={
                "DEBUG": "cyan",
                "INFO": "green",
                "WARNING": "yellow",
                "ERROR": "red",
                "CRITICAL": "red,bg_white",
            },
        )
    )
    handlers: list[logging.Handler] = [console]

    if log_file:
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(
            _PlainFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        handlers.append(file_handler)

    for handler in handlers:
        setattr(handler, _CLI_HANDLER_FLAG, True)
        _log.addHandler(handler)
    # The logger must pass the most verbose level any handler wants.
    _log.setLevel(logging.DEBUG if log_file else console_level)


class _Cli:
    """
    Command-line facade over :class:`Eurostat`, exposed through python-fire.

    python-fire turns each method into a subcommand. Dimension filters and other
    query parameters are passed as flags (``--geo DE --freq Q``); a list of codes
    is written as ``--geo '[DE,FR]'``. Methods return JSON or plain text.

    The constructor's parameters become global flags, accepted with any
    command: ``--lang``, ``--log-level`` and ``--log-file``.
    """

    def __init__(
        self,
        lang: str = "en",
        log_level: str = "WARNING",
        log_file: str | None = None,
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
        """
        _configure_logging(log_level, str(log_file) if log_file else None)
        self._es = Eurostat(lang=lang)

    def data(
        self,
        dataset: str,
        *,
        limit: int | None = None,
        labels: bool = True,
        **params: Any,
    ) -> str:
        """
        Print a dataset's tidy observations as JSON.

        Args:
            dataset (str): The Eurostat dataset code, e.g. ``iww_go_qnave``.
            limit (int | None): Print only the first ``limit`` observations.
            labels (bool): Include a ``<dim>_label`` field next to each code.
            **params (Any): Dimension filters and query parameters
                (e.g. ``--geo DE --sinceTimePeriod 2020``).

        Returns:
            str: The observations as a JSON array.
        """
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


def main() -> None:
    """
    Run the Fire-generated command-line interface.

    For example::

        eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
        eurostat-client dimensions tran_hv_frmod --geo DE
        eurostat-client categories tran_hv_frmod geo --geo DE

    Raises:
        SystemExit: With code 1 after printing a concise message for an expected
            error (HTTP failure, unknown dimension).
    """
    import fire  # Imported lazily so the library does not load Fire.

    try:
        fire.Fire(_Cli, name="eurostat-client")
    except (requests.RequestException, ValueError, KeyError) as exc:
        # The traceback still goes to the log (shown with --log-level DEBUG and
        # always written to --log-file).
        _log.debug("Command failed", exc_info=True)
        print(f"Error: {exc}", file=sys.stderr)  # ruff: ignore[print] - CLI error output
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
