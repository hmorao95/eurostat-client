"""
This module provides the command-line interface of :mod:`eurostat_client`, built with python-fire.

:class:`_Cli` maps each subcommand onto a :class:`~eurostat_client.Eurostat`
method; :func:`main` runs it with one-line error messages, and :func:`cli` is
the target of the ``eurostat-client`` console script and of
``python -m eurostat_client``.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import io  # For rewrapping redirected output as UTF-8
import json  # For printing rows and categories as JSON
import sys  # For the standard streams
import warnings  # For logging missing-code warnings
from typing import TYPE_CHECKING, Any, TextIO  # For type hints

import requests  # For catching request errors to report them cleanly
from wrapkit.cli import run  # For running Fire with clean error reporting
from wrapkit.log import (
    LOG_LEVELS,  # For the log levels
    PlainFormatter,  # For the plain log-file formatter
    configure_logging,  # For the CLI's console and log-file handlers
)

from eurostat_client.client import Eurostat, _log  # For the default client and logger
from eurostat_client.exceptions import (
    ExtractionPendingError,  # For reporting an extraction still in preparation
    MissingCodesWarning,  # For logging missing codes
)

if TYPE_CHECKING:
    import pandas as pd  # For the DataFrame type


# Levels accepted by the CLI's ``--log-level`` flag.
_LOG_LEVELS = LOG_LEVELS

# Marks the handlers the CLI installs, so reconfiguring replaces them instead of
# stacking duplicates.
_CLI_HANDLER_FLAG = "_eurostat_client_cli_handler"


# --------------------------------------------------------------------------- #
# Command-line interface
# --------------------------------------------------------------------------- #


# The log file's formatter: tracebacks are always written without color.
_PlainFormatter = PlainFormatter


def _configure_logging(level: str = "WARNING", log_file: str | None = None) -> None:
    """
    This function attaches the CLI's console (and optional file) handlers to the package logger.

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


def _code_lists(params: dict[str, Any]) -> dict[str, Any]:
    """
    This function splits the code lists that Fire passed on as one text.

    Fire reads ``[DE,FR]`` as a Python list with bare words allowed. A list
    holding a code that is not valid Python, such as ``[01012100,01012910]``
    (leading zeros) or ``[Y15-24,Y15-64]`` (hyphens), arrives as text. It is
    split at its commas, which Eurostat's codes do not contain, and every
    code stays text.

    Args:
        params (dict[str, Any]): The filters and query parameters from Fire.

    Returns:
        dict[str, Any]: The same parameters, with such texts as lists.
    """

    def split(value: object) -> object:
        if not (
            isinstance(value, str) and value.startswith("[") and value.endswith("]")
        ):
            return value
        codes = (code.strip().strip("'\"") for code in value[1:-1].split(","))
        return [code for code in codes if code]

    return {name: split(value) for name, value in params.items()}


class _Cli:
    """
    This class is the command-line facade over :class:`Eurostat`, exposed through python-fire.

    python-fire turns each method into a subcommand. Dimension filters and other
    query parameters are passed as flags (``--geo DE --freq Q``); a list of codes
    is written as ``--geo '[DE,FR]'``, each code as Eurostat spells it
    (``--product '[01012100,01012910]'``). Methods return JSON or plain text.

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
        This method sets up CLI logging and the default client.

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
        This method prints a dataset's observations as JSON (or, with ``--tidy``, a table).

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
                dataset, None, tidy=True, **_code_lists(params)
            )
            if limit is not None:
                frame = frame.head(limit)
            return frame.to_string(index=False)
        rows = self._es.data(
            dataset, None, include_labels=labels, **_code_lists(params)
        )
        if limit is not None:
            rows = rows[:limit]
        return json.dumps(rows, indent=2, ensure_ascii=False)

    def dimensions(self, dataset: str, **params: Any) -> str:
        """
        This method prints a dataset's dimensions with their number of categories.

        Args:
            dataset (str): The Eurostat dataset code.
            **params (Any): Dimension filters to keep the request small.

        Returns:
            str: One line per dimension: ``id (label): N categories``.
        """
        dims = self._es.dimensions(dataset, None, **_code_lists(params))
        return "\n".join(
            f"{dim} ({meta['label']}): {len(meta['categories'])} categories"
            for dim, meta in dims.items()
        )

    def categories(self, dataset: str, dimension: str, **params: Any) -> str:
        """
        This method prints one dimension's ``code -> label`` map as JSON.

        Args:
            dataset (str): The Eurostat dataset code.
            dimension (str): The dimension id, e.g. ``geo``.
            **params (Any): Dimension filters to keep the request small.

        Returns:
            str: The categories as a JSON object.

        Raises:
            ValueError: If the dataset has no such dimension.
        """
        dims = self._es.dimensions(dataset, None, **_code_lists(params))
        if dimension not in dims:
            msg = f"unknown dimension {dimension!r}; available: {', '.join(dims)}"
            raise ValueError(msg)
        return json.dumps(dims[dimension]["categories"], indent=2, ensure_ascii=False)

    def raw(self, dataset: str, **params: Any) -> str:
        """
        This method prints the raw JSON-stat payload.

        Args:
            dataset (str): The Eurostat dataset code.
            **params (Any): Dimension filters and query parameters.

        Returns:
            str: The payload as JSON.
        """
        return json.dumps(
            self._es.dataset_json(dataset, None, **_code_lists(params)),
            indent=2,
            ensure_ascii=False,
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
        This method writes a dataset to a Parquet file and reports where it went.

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
            str(path),
            dataset,
            None,
            tidy=tidy,
            include_labels=labels,
            **_code_lists(params),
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
        This method creates or incrementally updates a CSV extract and reports the row count.

        Args:
            path (str): The CSV to create or update.
            dataset (str): The Eurostat dataset code.
            labels (bool): Include ``<dim>_label`` columns (default shape).
            tidy (bool): Keep the extract in the tidy shape.
            **params (Any): Dimension filters and query parameters.

        Returns:
            str: wrapkit's status line, such as ``Added 1 new and 2 revised
            rows -> x.csv (6 rows)``.
        """
        result = self._es.update_extract(
            str(path),
            dataset,
            None,
            tidy=tidy,
            include_labels=labels,
            **_code_lists(params),
        )
        if result is None:
            return f"The pull returned no observations; {path} left as it is"
        return result.summary()


# Python's own warning printer, which the CLI keeps for every other warning.
_SHOW_WARNING = warnings.showwarning


def _cli_showwarning(  # ruff: ignore[too-many-parameters, too-many-positional-parameters] - the signature of warnings.showwarning
    message: Warning | str,
    category: type[Warning],
    filename: str,
    lineno: int,
    file: TextIO | None = None,
    line: str | None = None,
) -> None:
    """
    This function shows a warning on the command line.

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
    This function runs the Fire-generated command-line interface.

    For example::

        eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
        eurostat-client dimensions tran_hv_frmod --geo DE
        eurostat-client categories tran_hv_frmod geo --geo DE
        eurostat-client data sts_inpr_m --geo DE --nace_r2 C --tidy
        eurostat-client update-csv inpr.csv sts_inpr_m --geo DE --tidy
        eurostat-client --comext data DS-045409 --reporter EU --partner AE \
            --product 27101999 --flow 1 --freq M --sinceTimePeriod 2025-01

    An expected error (HTTP failure, unknown dimension, an extraction that
    Eurostat is still preparing after 15 minutes of polling) prints a one-line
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
                ExtractionPendingError,
                MissingCodesWarning,
            ),
            bool_flags=("tidy", "labels", "comext"),
        )


def _utf8_pipes() -> None:
    """
    This function writes UTF-8 to stdout and stderr when they are pipes or files.

    On Windows, Python writes to a pipe or a file in the ANSI code page
    (cp1252), so non-ASCII labels such as ``Türkiye`` piped to another program or
    redirected to a file arrive garbled or fail to encode. An
    interactive console is left alone: Python already writes Unicode to it.
    The original streams are changed, as colorama (imported with colorlog)
    wraps ``sys.stdout`` on Windows and writes through to them.
    """
    for stream in (sys.__stdout__, sys.__stderr__):
        if isinstance(stream, io.TextIOWrapper) and not stream.isatty():
            stream.reconfigure(encoding="utf-8")


def cli() -> None:
    """
    This function runs the ``eurostat-client`` console script (and ``python -m eurostat_client``).

    The console-script wrapper passes the entry point's return value to
    ``sys.exit``; this returns ``None``, so a successful command exits 0
    after Fire has printed its output. Piped output is UTF-8.
    """
    _utf8_pipes()
    main()
