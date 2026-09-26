#!/usr/bin/env python3
"""
Eurostat client: the EU open statistics dissemination API.

A generic wrapper over the Eurostat dissemination REST API. It works for any
dataset code (e.g. `sts_inpr_m`, `iww_go_qnave`, `tran_hv_frmod`), fetches the
JSON-stat response, and unpacks its flat value array into tidy per-observation
rows with every dimension decoded to both code and label.

JSON-stat packs observations as a single flattened array indexed row-major over
the dimensions in `id`/`size`; this client unravels that index back into each
dimension's category, so you get dicts like
`{"geo": "DE", "geo_label": "Germany", "time": "2022-Q3", "value": 118.4, ...}`.

Dependencies: requests (required); pandas (optional, for to_dataframe()).

    from eurostat import Eurostat
    es = Eurostat()
    rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
    dims = es.dimensions("iww_go_qnave")          # {dim: {"label":..., "categories": {...}}}
    df   = es.to_dataframe("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C"})
"""

from __future__ import annotations

from math import prod
from typing import Any, Iterator

import requests
from requests.adapters import HTTPAdapter

try:
    from urllib3.util.retry import Retry
except Exception:  # pragma: no cover
    from requests.packages.urllib3.util.retry import Retry  # type: ignore

__all__ = ["Eurostat"]

BASE = "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"


def build_session(user_agent: str = "eurostat-client/1.0 (+public-data)") -> requests.Session:
    session = requests.Session()
    session.headers["User-Agent"] = user_agent
    retry = Retry(
        total=5, backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset({"GET"}),
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    return session


class Eurostat:
    """Wrapper over the Eurostat dissemination API (JSON-stat)."""

    def __init__(
        self,
        base: str = BASE,
        session: requests.Session | None = None,
        timeout: int = 90,
        lang: str = "en",
    ) -> None:
        self.base = base.rstrip("/")
        self.session = session or build_session()
        self.timeout = timeout
        self.lang = lang

    # ---- raw fetch -----------------------------------------------------

    def dataset_json(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, Any]:
        """
        Raw JSON-stat for a dataset. `filters` maps a dimension to a code or a list
        of codes (repeated query keys, e.g. {"geo": ["DE", "FR"]}). `extra` passes
        through any other query parameter, such as sinceTimePeriod / untilTimePeriod
        / time / lang.
        """
        params: dict[str, Any] = {"format": "JSON", "lang": self.lang}
        if filters:
            params.update(filters)
        params.update(extra)
        resp = self.session.get(f"{self.base}/{dataset}", params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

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
        Yield one tidy dict per observation, decoding every dimension. Only cells
        that carry a value are yielded (JSON-stat omits empties).
        """
        payload = self.dataset_json(dataset, filters, **extra)
        yield from _tidy(payload, include_labels=include_labels)

    def data(self, dataset: str, filters: dict[str, Any] | None = None, **kwargs) -> list[dict[str, Any]]:
        """All observations as a list (see `iter_data`)."""
        return list(self.iter_data(dataset, filters, **kwargs))

    def dimensions(
        self, dataset: str, filters: dict[str, Any] | None = None, **extra: Any
    ) -> dict[str, dict[str, Any]]:
        """
        The dataset's dimensions in order: {dim_id: {"label": ..., "categories":
        {code: label}}}. Pass a tight `filters` (e.g. one geo, one time) to keep the
        metadata request small.
        """
        payload = self.dataset_json(dataset, filters, **extra)
        out: dict[str, dict[str, Any]] = {}
        for dim_id in payload["id"]:
            dim = payload["dimension"][dim_id]
            cats = dim["category"]
            index = cats["index"]
            labels = cats.get("label", {})
            # order categories by their position
            ordered = sorted(index, key=lambda c: index[c])
            out[dim_id] = {
                "label": dim.get("label", dim_id),
                "categories": {c: labels.get(c, c) for c in ordered},
            }
        return out

    # ---- optional pandas ----------------------------------------------

    def to_dataframe(self, dataset: str, filters: dict[str, Any] | None = None, **kwargs):
        """Observations as a pandas DataFrame."""
        try:
            import pandas as pd  # noqa: WPS433
        except ImportError as exc:  # pragma: no cover
            raise ImportError("pandas is required for to_dataframe().") from exc
        return pd.DataFrame(self.data(dataset, filters, **kwargs))


def _tidy(payload: dict[str, Any], *, include_labels: bool) -> Iterator[dict[str, Any]]:
    ids: list[str] = payload["id"]
    sizes: list[int] = payload["size"]
    # strides for a row-major flattened array
    strides = [prod(sizes[j + 1:]) for j in range(len(sizes))]
    # position -> code for each dimension
    pos_to_code: dict[str, dict[int, str]] = {}
    labels_of: dict[str, dict[str, str]] = {}
    for dim_id in ids:
        cats = payload["dimension"][dim_id]["category"]
        pos_to_code[dim_id] = {p: c for c, p in cats["index"].items()}
        labels_of[dim_id] = cats.get("label", {})

    values = payload.get("value", {})
    status = payload.get("status", {}) or {}
    items = values.items() if isinstance(values, dict) else enumerate(values)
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


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="Eurostat dissemination API quick lookup.")
    parser.add_argument("dataset", help="Dataset code, e.g. iww_go_qnave.")
    parser.add_argument("--filter", action="append", default=[], metavar="DIM=CODE",
                        help="Dimension filter, repeatable (e.g. --filter geo=DE --filter freq=Q).")
    parser.add_argument("--dims", action="store_true", help="Print the dataset's dimensions and exit.")
    parser.add_argument("--limit", type=int, default=8)
    args = parser.parse_args()

    filters: dict[str, Any] = {}
    for f in args.filter:
        k, _, v = f.partition("=")
        filters.setdefault(k, []).append(v) if k in filters else filters.update({k: v})

    es = Eurostat()
    if args.dims:
        for dim, meta in es.dimensions(args.dataset, filters or None).items():
            print(f"{dim} ({meta['label']}): {len(meta['categories'])} categories")
    else:
        rows = es.data(args.dataset, filters or None)
        print(f"{len(rows)} observations")
        print(json.dumps(rows[: args.limit], indent=2, ensure_ascii=False))
