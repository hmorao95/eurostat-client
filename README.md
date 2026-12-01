# eurostat-api

[![CI](https://github.com/hmorao95/eurostat-api/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/eurostat-api/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](CHANGELOG.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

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
- An async client, `AsyncEurostat`, fetches many datasets concurrently.
- Retries transient failures (HTTP 429 and 5xx) with exponential backoff.

The API is public: no key or account is needed.

> **Breaking change in the package layout.** The client used to be a single
> module imported as `eurostat`, which clashes with the unrelated
> [`eurostat`](https://pypi.org/project/eurostat/) package on PyPI. It is now the
> package `eurostat_client`: replace `from eurostat import Eurostat` with
> `from eurostat_client import Eurostat`. The classes and methods are unchanged.
> See the [CHANGELOG](CHANGELOG.md).

## Installation

```bash
git clone https://github.com/hmorao95/eurostat-api.git
cd eurostat-api
uv sync
```

To use it from another uv project, with the optional pandas support:

```bash
uv add "eurostat-api[pandas] @ git+https://github.com/hmorao95/eurostat-api"
```

pandas and pyarrow are installed in any case, as dependencies of
[wrapkit](https://github.com/hmorao95/wrapkit), the shared helper package.

## Usage

```python
from eurostat_client import Eurostat

es = Eurostat()

# Filters map a dimension to a code or a list of codes (repeated query keys)
rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
rows = es.data("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C", "s_adj": "CA"})

# Restrict the time range with the API's own parameters
recent = es.data(
    "sts_inpr_m",
    {"geo": "DE", "nace_r2": "C"},
    sinceTimePeriod="2015",
    untilTimePeriod="2024",
)

# Inspect a dataset's dimensions and their code -> label maps
dims = es.dimensions("tran_hv_frmod", {"geo": "DE"})
for dim, meta in dims.items():
    print(dim, meta["label"], len(meta["categories"]))

# Raw JSON-stat, or a DataFrame (needs the pandas extra)
payload = es.dataset_json("iww_go_qnave", {"geo": "DE"})
df = es.to_dataframe("sts_inpr_m", {"geo": "DE", "nace_r2": "C"})
```

Notes:

- **Codes and labels.** Every observation carries each dimension's code plus a
  `<dim>_label`. Pass `include_labels=False` to omit the labels. Labels follow
  the client language (`Eurostat(lang="fr")`; `en`, `fr` or `de`).
- **Filtering keeps requests small.** Eurostat rejects requests whose result would
  exceed its cell limit; filter by `geo`, `unit`, time, etc. to stay under it.
- **Time range** uses the API parameters `sinceTimePeriod` / `untilTimePeriod` /
  `time`, passed as keyword arguments.
- **Flags** (e.g. provisional, estimate) are attached as a `flag` field when
  present.

## Tidy output

`to_dataframe(..., tidy=True)` returns the tidy shape shared by the sibling API
wrappers (eia-api and others), so extracts from different sources stack
cleanly. The default output is unchanged; `tidy` is opt-in.

```python
df = es.to_dataframe("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C"}, tidy=True)
#         date freq indic_bt nace_r2 s_adj geo  value unit
# 0 2015-01-01    M     PROD       C    CA  DE   98.1  I21
```

The columns are exactly, in order:

- `date`: the start of the period as tz-naive `datetime64[ns]` (`2022` is
  2022-01-01, `2022-S2` and `2022-Q3` are 2022-07-01, `2022-03` is 2022-03-01,
  `2022-W05` is that ISO week's Monday);
- one string column per JSON-stat dimension except time and `unit`, named after
  the dimension id (`freq`, `geo`, `nace_r2`, ...), in the dataset's dimension
  order, holding codes, not labels;
- `value`: `float64` (non-numeric values become `NaN`, the row is kept);
- `unit`: the code of the dataset's `unit` dimension (e.g. `I21`, `THS_T`), or
  `<NA>` if the dataset has none.

Labels and status flags are dropped. Rows are sorted by the dimension columns,
then `unit`, then `date`.

## Polars

Install the `polars` extra and pass `as_polars=True` (with or without `tidy`):

```bash
uv add "eurostat-api[polars] @ git+https://github.com/hmorao95/eurostat-api"
```

```python
pl_df = es.to_dataframe("sts_inpr_m", {"geo": "DE"}, tidy=True, as_polars=True)
```

## Incremental updates

`update_csv` keeps a CSV extract current. The first run writes the full extract;
later runs fetch the dataset again, append new observations, overwrite revised
values and flags, keep history that is no longer in the fresh pull (for example
outside a moving `sinceTimePeriod`), and return only the new or revised rows. If
nothing changed the file is left untouched.

```python
changed = es.update_csv("inpr_de.csv", "sts_inpr_m", {"geo": "DE", "nace_r2": "C"})
changed = es.update_csv("inpr_tidy.csv", "sts_inpr_m", {"geo": "DE"}, tidy=True)

# The file-free building block: only the rows missing from what you hold.
new = es.new_observations(old_frame_or_csv_path, "sts_inpr_m", {"geo": "DE"})
```

A row is identified by its dimension codes, including `time` and `unit` (in the
tidy shape: `date`, the dimension columns and `unit`); labels never count. Use the
same `tidy` setting the extract was made with.

## Parquet

```python
es.to_parquet("inpr.parquet", "sts_inpr_m", {"geo": "DE"}, tidy=True)
```

Parquet needs `pyarrow`, which is part of the `pandas` extra.

## Async

`AsyncEurostat` (also `Eurostat.AsyncAPI`) mirrors the read methods over
`httpx`, with the same arguments and output. `to_dataframes` fetches several
datasets concurrently, keeping at most `max_concurrency` (default 4) requests in
flight; failed requests are retried like the sync session (429/5xx, backoff).

```python
import asyncio

from eurostat_client import AsyncEurostat


async def main() -> None:
    async with AsyncEurostat(max_concurrency=4) as es:
        frames = await es.to_dataframes(
            {
                "sts_inpr_m": {"geo": "DE", "nace_r2": "C"},
                "prc_hicp_manr": {"geo": "DE"},
            },
            tidy=True,
        )


asyncio.run(main())
```

The sync client has the same `to_dataframes`, fetching one dataset after another.

## Command line

Filters and other query parameters are flags; a list of codes is written as
`'[DE,FR]'`.

```bash
uv run eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
uv run eurostat-client data sts_inpr_m --geo '[DE,FR]' --nace_r2 C --sinceTimePeriod 2020 --labels=False
uv run eurostat-client dimensions tran_hv_frmod --geo DE
uv run eurostat-client categories tran_hv_frmod geo --geo DE
uv run eurostat-client raw iww_go_qnave --geo DE --sinceTimePeriod 2024
uv run eurostat-client data sts_inpr_m --geo DE --nace_r2 C --tidy --limit 12
uv run eurostat-client to-parquet inpr.parquet sts_inpr_m --geo DE --tidy
uv run eurostat-client update-csv inpr.csv sts_inpr_m --geo DE --nace_r2 C
uv run python -m eurostat_client --help
```

`data` and `categories` print JSON (`data --tidy` prints the tidy table);
`dimensions` prints one line per dimension. `to-parquet` and `update-csv` take
the output path first, then the dataset and the same filters as `data`, plus
`--tidy` and `--labels=False`.
Pass `--lang fr` before the subcommand for French labels.

## Logging

The library logs to the `eurostat_client` logger and stays silent until you
attach a handler. Each request (dataset and query) and its HTTP status with the
elapsed time go out at `DEBUG`; one summary line per fetch (the number of
observations) goes out at `INFO`. The API needs no key, so there is nothing to
redact. Retries of transient errors happen inside `urllib3`, which logs them on
its own loggers. `update_csv` logs what it did at `INFO` (created, already up to
date, or how many rows it upserted). The async client logs the same lines; its
retries go out at `DEBUG`, and `httpx` logs each request URL at `INFO` on its
own logger (nothing secret is in it).

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("eurostat_client").setLevel(logging.INFO)
```

On the command line, two flags work with any command (before or after it):

```bash
# Colored log lines on stderr; stdout keeps only the command's output
uv run eurostat-client data iww_go_qnave --geo DE --limit 8 --log-level info

# Also append a full DEBUG log with timestamps
uv run eurostat-client --log-file eurostat.log dimensions tran_hv_frmod --geo DE
```

`--log-level` takes `debug`, `info`, `warning` (the default, which keeps the
CLI quiet) or `error`. When a command fails, the short error is printed as before
and the full traceback goes to the log (visible with `--log-level debug`, always
kept in `--log-file`).

## Documentation

A Sphinx site (installation, usage, API reference, glossary, changelog) lives in
`docs/`. Build it locally with
`uv run --group docs sphinx-build docs docs/_build/html` and open
`docs/_build/html/index.html`. CI builds it on every push and pull request
(warnings are errors) and keeps the HTML as a downloadable `docs-html` artifact
of the run; it is not deployed anywhere.

## Development

See [AGENTS.md](AGENTS.md) for the quality gate (ruff, codespell, deptry,
interrogate, strict mypy, ty and pytest), which CI runs on every push. The tests
use a fake HTTP session and never call the API; the one test marked `live` is
deselected by default (run it with `uv run pytest -m live`).

In a clone, `uv sync` uses Python 3.12, set in `.python-version` (uv downloads
it if needed). On Windows, avoid 3.10 and 3.11 in a clone whose path has
non-ASCII characters, such as `C:\Users\João\...`. Those versions read the
editable install's `.pth` file in the ANSI code page, so the path comes out
garbled and `import eurostat_client` fails with `ModuleNotFoundError`. On 3.10,
setting `PYTHONUTF8=1` fixes it. On 3.11 it does not, so move the clone to an
ASCII-only path or set `PYTHONPATH=src`. A regular, non-editable install is not
affected.

## Citation

If you use this package, please cite it (see [CITATION.cff](CITATION.cff)):

> Morão, H. (2026). *eurostat-api* (version 0.2.4). https://github.com/hmorao95/eurostat-api

## License

- **Code:** MIT (see [LICENSE](LICENSE)).
- **Data:** Eurostat data is generally free to reuse with attribution; see the
  Eurostat copyright notice. This client only retrieves it.

Not affiliated with or endorsed by Eurostat.
