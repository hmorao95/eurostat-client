"""
This module provides helpers for incremental updates of a stored extract; no HTTP.

:meth:`eurostat_client.Eurostat.update_csv` and
:meth:`eurostat_client.Eurostat.new_observations` use them to find the key
columns, read a stored CSV back, pick the new and revised rows and write the
merged file.
"""

from __future__ import annotations  # For postponed evaluation of annotations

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


def _upsert(
    existing: pd.DataFrame, fresh: pd.DataFrame, key_cols: list[str]
) -> pd.DataFrame:
    """
    This function merges a fresh pull into a prior extract, fresh rows winning on a key clash.

    History absent from ``fresh`` is kept. The result is sorted by the key
    (with ``date`` last, so each series reads in time order).

    Args:
        existing (pd.DataFrame): The prior extract.
        fresh (pd.DataFrame): The freshly fetched frame.
        key_cols (list[str]): The identifying columns.

    Returns:
        pd.DataFrame: The combined extract.
    """
    import pandas as pd  # For merging rows, imported only when used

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
    This function creates or upserts a CSV extract from a fresh pull (see ``update_csv``).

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
