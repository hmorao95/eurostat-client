"""
This module finds requested codes that have no observation; no HTTP.

When a filter asks for a code the response does not contain (not a code of the
dataset, or no data for the request), the clients issue a
:class:`~eurostat_client.exceptions.MissingCodesWarning` naming those codes.
"""

from __future__ import annotations  # For postponed evaluation of annotations

import warnings  # For warning about codes with no observation
from pathlib import Path  # For the package directory warnings skip
from typing import TYPE_CHECKING, Any  # For type hints

from eurostat_client.exceptions import MissingCodesWarning  # For the warning it issues
from eurostat_client.jsonstat import (
    _strides,  # For the cube strides
    _value_items,  # For the observed values
)

if TYPE_CHECKING:
    from collections.abc import Mapping  # For the parameter mapping type

# The package's own directory: a MissingCodesWarning skips the frames in it, so
# it points at the caller's line however deep the call chain is.
_PACKAGE_DIR = str(Path(__file__).parent)

# The containers several codes come in (the clients turn every other collection
# into a list); anything else is one code.
_CODE_LISTS = (list, tuple)

# At most this many unobserved codes per dimension are named in the warning.
_MAX_CODES_SHOWN = 10


# --------------------------------------------------------------------------- #
# Requested codes without observations (MissingCodesWarning)
# --------------------------------------------------------------------------- #


def _requested_codes(
    ids: list[str], params: Mapping[str, Any]
) -> dict[int, dict[str, str]]:
    """
    This function collects the filter codes sent for each of a payload's dimensions.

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
    This function finds which requested codes the payload lists but has no value for.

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
    This function returns the requested codes that have no observation in a payload.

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
    This function builds the text of a :class:`MissingCodesWarning`.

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
    This function issues a :class:`MissingCodesWarning` if requested codes have no data.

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
