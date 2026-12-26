"""
This module unpacks Eurostat's JSON-stat payloads into rows and frames; no HTTP.

JSON-stat packs observations as a single flattened array indexed row-major
over the dimensions in ``id``/``size``. These helpers unravel that index back
into each dimension's category, describe the dimensions, parse Eurostat time
codes and build the wide-label, tidy and polars frames.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import re  # For parsing time codes and snake-casing dimension ids
from collections.abc import Mapping  # For checking the shape of a multi-dataset answer
from datetime import datetime  # For the period start dates
from math import prod  # For the strides of the value cube
from typing import TYPE_CHECKING, Any  # For type hints

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator  # For argument and iterator types

    import pandas as pd  # For the DataFrame and Series types
    import polars as pl  # For the polars return type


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


def _dimensions(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """
    This function describes a JSON-stat payload's dimensions, in order.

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
    This function normalises a multi-dataset request into ``(code, filters)`` pairs.

    Args:
        datasets (Mapping[str, dict[str, Any] | None] | Iterable[str]): Codes
            mapped to filters, or bare codes (no filters).

    Returns:
        list[tuple[str, dict[str, Any] | None]]: The pairs, in the order given;
        a set of codes, which has no fixed order, is sorted.
    """
    if isinstance(datasets, Mapping):
        return list(datasets.items())
    if isinstance(datasets, (set, frozenset)):
        datasets = sorted(datasets)
    return [(code, None) for code in datasets]


# --------------------------------------------------------------------------- #
# Tidy and polars output
# --------------------------------------------------------------------------- #


def _time_dim(payload: dict[str, Any]) -> str:
    """
    This function returns the id of a payload's time dimension.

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
    This function turns a dimension id into a snake_case column name.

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
    This function parses a Eurostat time code into the start of its period.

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
    This function builds the tidy frame (``date``, dimensions, ``value``, ``unit``).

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
    import pandas as pd  # For the tidy frame, imported only when used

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
    This function turns a JSON-stat payload into the default or the tidy DataFrame.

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
        import pandas as pd  # For the optional DataFrame, imported on demand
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
    This function converts a pandas frame to polars, with a clear error if polars is missing.

    Args:
        frame (pd.DataFrame): The frame to convert.

    Returns:
        pl.DataFrame: The same data as a polars frame; an ``ImportError`` that
        names the ``polars`` extra if polars is not installed.
    """
    from wrapkit.frames import as_polars  # For the polars conversion (imports pandas)

    return as_polars(frame, "eurostat-client")


def _tidy(payload: dict[str, Any], *, include_labels: bool) -> Iterator[dict[str, Any]]:
    """
    This function unravels a JSON-stat payload into tidy observation dicts.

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
    This function returns the strides of a row-major array with the given dimension sizes.

    Args:
        sizes (list[int]): The number of categories of each dimension, in order.

    Returns:
        list[int]: How far the flat index moves per step of each dimension.
    """
    return [prod(sizes[j + 1 :]) for j in range(len(sizes))]


def _value_items(payload: dict[str, Any]) -> Iterable[tuple[Any, Any]]:
    """
    This function returns a payload's ``(flat index, value)`` pairs, null cells included.

    JSON-stat sends ``value`` either as a dict keyed by the flat index (as a
    string) or as a list.

    Args:
        payload (dict[str, Any]): The JSON-stat payload.

    Returns:
        Iterable[tuple[Any, Any]]: The pairs, in the payload's order.
    """
    values = payload.get("value", {})
    return values.items() if isinstance(values, dict) else enumerate(values)
