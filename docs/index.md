# eurostat-client

A generic Python client for the **Eurostat dissemination API** (EU open
statistics). It works for any dataset code, fetches the JSON-stat response, and
unpacks it into tidy per-observation rows with every dimension decoded to both
code and label.

Eurostat returns observations as a single flattened array indexed row-major over
the dataset's dimensions. This client unravels that index back into each
dimension's category, so instead of a packed array you get rows like
`{"geo": "DE", "geo_label": "Germany", "time": "2022-Q3", "value": 118.4}`.

- Works for any dataset code (`sts_inpr_m`, `iww_go_qnave`, `tran_hv_frmod`, ...).
- Filters map a dimension to a code or a list of codes.
- Decodes each dimension to its code and label, and attaches status flags
  (provisional, estimate, ...).
- Lists a dataset's dimensions and their `code -> label` maps.
- Returns plain dicts, or a pandas DataFrame with the optional `pandas` extra:
  the default shape, an opt-in tidy shape (`tidy=True`) shared with the sibling
  wrappers, or a polars frame (`as_polars=True`, `polars` extra).
- Keeps a CSV extract current with `update_csv` and writes Parquet with
  `to_parquet`.
- An async client, {py:class}`~eurostat_client.AsyncEurostat`, fetches many
  datasets concurrently.
- Keeps to one request per second, retries transient failures (HTTP 429 and
  5xx) with exponential backoff, and polls extractions Eurostat prepares
  asynchronously.

The API is public: no key or account is needed.

```python
from eurostat_client import Eurostat

es = Eurostat()
rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
df = es.to_dataframe("sts_inpr_m", {"geo": "DE", "nace_r2": "C"}, tidy=True)
```

```{toctree}
:maxdepth: 2
:caption: Guide

installation
usage
```

```{toctree}
:maxdepth: 2
:caption: Reference

layout
api
glossary
changelog
```
