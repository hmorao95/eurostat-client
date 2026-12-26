"""
This module provides helpers for incremental updates of a stored extract; no HTTP.

:meth:`eurostat_client.Eurostat.new_observations` uses them to find the key
columns, read a stored CSV back and pick the new and revised rows.
:meth:`eurostat_client.Eurostat.update_csv` hands the update itself to
wrapkit's ``update_frame``, which also writes the file with reproducible bytes.
"""

from __future__ import annotations  # For postponed evaluation of annotations

from dataclasses import replace  # For dropping added columns from a result
from pathlib import Path  # For the CSV and Parquet paths
from typing import TYPE_CHECKING  # For imports needed only by the type checker

from wrapkit.log import package_logger  # For the package logger

from eurostat_client.jsonstat import (
    _LABEL_SUFFIX,  # For the label column suffix
    _MEASURE_COLUMNS,  # For the measure columns
)

# The package logger: the same logger object as the client's (getLogger by name).
_log = package_logger("eurostat_client")

if TYPE_CHECKING:
    import pandas as pd  # For the DataFrame and Series types
    from wrapkit.incremental import UpdateResult  # For the update's outcome


# --------------------------------------------------------------------------- #
# Incremental update (update_csv / new_observations)
# --------------------------------------------------------------------------- #


def _key_columns(frame: pd.DataFrame) -> list[str]:
    """
    This function returns the columns that identify an observation.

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
    This function renders a column as comparable strings, ``""`` for a missing value.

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
    This function flags the positions where a measurement did not change.

    Numbers compare numerically (so ``10`` equals ``10.0`` after a CSV round
    trip), anything else as text; two missing values count as unchanged.

    Args:
        current (pd.Series): The freshly fetched values.
        previous (pd.Series): The stored values, aligned with ``current``.

    Returns:
        pd.Series: ``True`` where the value is unchanged.
    """
    import pandas as pd  # For comparing values, imported only when used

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
    This function loads a prior extract into a frame comparable with ``fresh``.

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
    import pandas as pd  # For reading the stored CSV, imported only when used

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
    This function returns the rows of ``fresh`` that are new (or revised) versus ``existing``.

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
    import pandas as pd  # For selecting rows, imported only when used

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


def _stored_columns(path: Path) -> list[str]:
    """
    This function returns the column names of a stored CSV, without reading its rows.

    Args:
        path (Path): The CSV.

    Returns:
        list[str]: The header's columns; empty for a missing or zero-byte file
        and for one without any columns (only blank lines).
    """
    import pandas as pd  # For reading the header, imported only when used

    if not path.exists() or path.stat().st_size == 0:
        return []
    try:
        return [str(c) for c in pd.read_csv(path, nrows=0, dtype=str).columns]
    except pd.errors.EmptyDataError:
        return []


def _check_shape(path: Path, stored: list[str], fresh: pd.DataFrame) -> None:
    """
    This function refuses to update a file of another shape than the fetched rows.

    Every column but ``flag`` must be in both. ``update_frame`` has this check
    too, but the option that lets a first ``flag`` column in turns it off for
    all columns: rows would lose their labels, and rows that differ only in a
    dimension the fetched rows lack would replace each other. A column that
    identifies rows must also hold a code in every row or, like the tidy
    ``unit`` of a dataset without units, in none. A file with both was mixed
    from two shapes, as version 0.5.1 and earlier could do.

    Args:
        path (Path): The CSV.
        stored (list[str]): Its columns.
        fresh (pd.DataFrame): The freshly fetched frame.

    Raises:
        SchemaChangeError: If the shapes differ.
    """
    import pandas as pd  # For reading the stored keys, imported only when used
    from wrapkit.incremental import (
        SchemaChangeError,
    )  # For the shape-change error, imports pandas

    fetched = [str(c) for c in fresh.columns]
    adds = [c for c in fetched if c not in stored and c != "flag"]
    lacks = [c for c in stored if c not in fetched and c != "flag"]
    problem = f"which adds {adds} and lacks {lacks}" if adds or lacks else ""
    if not problem:
        keys = _key_columns(fresh)
        held = pd.read_csv(
            path, usecols=keys, dtype=str, keep_default_na=False, na_values=[""]
        )
        both = pd.concat([held.isna(), fresh[keys].isna()])
        mixed = [c for c in keys if both[c].any() and not both[c].all()]
        problem = f"with and without a code in {mixed}" if mixed else ""
    if problem:
        msg = (
            f"{path} has another shape than this update, {problem}. Update a file "
            "with the dataset and the labels and tidy settings it was made with. "
            "If Eurostat has changed the dataset, or an earlier version mixed two "
            "shapes in the file, delete the file and fetch it again."
        )
        raise SchemaChangeError(msg)


def _update_csv(path: Path, fresh: pd.DataFrame) -> UpdateResult | None:
    """
    This function creates or upserts a CSV extract from a fresh pull with wrapkit's ``update_frame``.

    A row is keyed by :func:`_key_columns` and revised when ``value`` or
    ``flag`` changed (labels never count); rows are sorted by the key with
    ``date`` last, so each series reads in time order, and the file is written
    with the same bytes on every run. Two Eurostat cases are handled first:
    a stored file without any columns (the blank line an empty first pull
    used to write) is no extract, and the ``flag`` column, which comes and
    goes with the first and the last flagged observation, is added as missing
    to the side that lacks it, so rows that gain or lose a flag count as
    revised. Any other difference in columns is refused (see
    :func:`_check_shape`).

    Args:
        path (Path): The CSV to create or update.
        fresh (pd.DataFrame): The freshly fetched frame.

    Returns:
        UpdateResult | None: The outcome, its ``changes`` in the fetched
        columns; ``None`` when the pull was empty and the file was left as it
        is (and not created on a first run).
    """
    import pandas as pd  # For the added measure columns, imported only when used
    from wrapkit.incremental import (
        update_frame,
    )  # For the shared update, imports pandas

    # An empty pull adds nothing: leave the file as it is (or unwritten, so a
    # first run does not store an extract without rows).
    if fresh.empty:
        _log.info("The fresh pull is empty; %s left as it is", path)
        return None
    stored = _stored_columns(path)
    if not stored and path.exists() and path.stat().st_size:
        # Only blank lines: no extract, and wrapkit reads a zero-byte file as
        # a first run.
        path.write_bytes(b"")
    if stored:
        _check_shape(path, stored, fresh)
    lost = [c for c in _MEASURE_COLUMNS if c in stored and c not in fresh.columns]
    full = fresh.assign(
        **{c: pd.Series(None, index=fresh.index, dtype=object) for c in lost}
    )
    gained = bool(stored) and any(
        c in fresh.columns and c not in stored for c in _MEASURE_COLUMNS
    )
    key_cols = _key_columns(fresh)
    dates = [c for c in key_cols if c == "date"]
    numbers = [
        c
        for c in fresh.columns
        if c not in dates and pd.api.types.is_numeric_dtype(fresh[c])
    ]
    result = update_frame(
        path,
        full,
        key_cols,
        [c for c in key_cols if c not in dates] + dates,
        value_cols=list(_MEASURE_COLUMNS),
        number_cols=numbers,
        date_cols=dates,
        allow_schema_change=gained,
    )
    if result.created:
        _log.info("Created %s with %d rows", path, result.rows)
    elif not result.written:
        _log.info("%s is already up to date", path)
    else:
        _log.info(
            "Upserted %d new/revised rows into %s (%d rows total)",
            len(result.changes),
            path,
            result.rows,
        )
    if lost:
        result = replace(result, changes=result.changes.drop(columns=lost))
    return result
