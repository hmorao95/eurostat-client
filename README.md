# eurostat-client
*This project is independent and not affiliated with or endorsed by Eurostat or the European Commission.*
*It was built to make research data extraction from Eurostat less burdensome and more reproducible: every request is rate-limited, logged and recorded with its provenance.*

[![Tests](https://github.com/hmorao95/eurostat-client/actions/workflows/ci.yml/badge.svg)](https://github.com/hmorao95/eurostat-client/actions/workflows/ci.yml)
[![Docs](https://github.com/hmorao95/eurostat-client/actions/workflows/docs.yml/badge.svg)](https://github.com/hmorao95/eurostat-client/actions/workflows/docs.yml)
[![PyPI](https://img.shields.io/pypi/v/eurostat-client.svg)](https://pypi.org/project/eurostat-client/)
[![Downloads](https://static.pepy.tech/badge/eurostat-client/month)](https://pepy.tech/projects/eurostat-client)
[![GitHub release](https://img.shields.io/github/v/release/hmorao95/eurostat-client)](https://github.com/hmorao95/eurostat-client/releases)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json)](https://github.com/astral-sh/ruff)
[![Checked with mypy](https://img.shields.io/badge/mypy-checked-2a6db2.svg)](https://mypy-lang.org/)
[![pre-commit](https://img.shields.io/badge/pre--commit-enabled-brightgreen?logo=pre-commit)](https://github.com/pre-commit/pre-commit)
[![zizmor](https://img.shields.io/badge/%F0%9F%8C%88-zizmor-white?labelColor=white)](https://zizmor.sh/)
[![Keep a Changelog](https://img.shields.io/badge/changelog-Keep%20a%20Changelog-orange.svg)](https://keepachangelog.com)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](https://opensource.org/licenses/MIT)

A generic Python client for the **Eurostat dissemination API** (EU open
statistics). It works for any dataset code, fetches the JSON-stat response, and
unpacks it into tidy per-observation rows with every dimension decoded to both
code and label.

Eurostat returns observations as a single flattened array indexed row-major over
the dataset's dimensions. This client unravels that index back into each
dimension's category, so instead of a packed array you get rows like
`{"geo": "DE", "geo_label": "Germany", "time": "2022-Q3", "value": 118.4}`.

- Works for any dataset code (`sts_inpr_m`, `iww_go_qnave`, `tran_hv_frmod`, ...),
  and for Comext, Eurostat's detailed international trade database
  (`Eurostat.comext()`, e.g. CN8 trade in `DS-045409`).
- Filters map a dimension to a code or a list of codes. A requested code with
  no data in the response is reported with a `MissingCodesWarning` instead of
  vanishing silently.
- Decodes each dimension to its code and label, and attaches status flags
  (provisional, estimate, ...).
- Lists a dataset's dimensions and their `code -> label` maps.
- Returns plain dicts, or a pandas DataFrame with the optional `pandas` extra:
  the default shape, an opt-in tidy shape (`tidy=True`) shared with the sibling
  wrappers, or a polars frame (`as_polars=True`, `polars` extra).
- Keeps a CSV extract current with `update_csv` and writes Parquet with
  `to_parquet`.
- An async client, `AsyncEurostat`, fetches many datasets concurrently.
- Keeps to one request per second, retries transient failures (HTTP 429 and
  5xx) with exponential backoff, and polls extractions Eurostat prepares
  asynchronously. See [Request limits](#request-limits).

The API is public: no key or account is needed.

> **Breaking change in the package layout.** The client used to be a single
> module imported as `eurostat`, which clashes with the unrelated
> [`eurostat`](https://pypi.org/project/eurostat/) package on PyPI. It is now the
> package `eurostat_client`: replace `from eurostat import Eurostat` with
> `from eurostat_client import Eurostat`. The classes and methods are unchanged.
> See the CHANGELOG.

## Installation

```bash
uv add eurostat-client      # in a uv project
pip install eurostat-client  # or with pip
```

With the optional pandas support:

```bash
uv add "eurostat-client[pandas]"      # or: pip install "eurostat-client[pandas]"
```

pandas and pyarrow are installed in any case, as dependencies of
[wrapkit](https://pypi.org/project/wrapkit/), the shared helper package.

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
- **Several codes** may be a list, a tuple, a set, an array, a pandas column or
  index, or a generator, in every method of both clients. Repeated codes of a
  column are sent once and the codes of a set in alphabetical order. An empty
  collection raises `ValueError` instead of fetching every category, and so
  does a missing value in it (use `.dropna()` on a pandas column).
- **Filtering keeps requests small.** Eurostat rejects requests whose result would
  exceed its cell limit; filter by `geo`, `unit`, time, etc. to stay under it.
- **Time range** uses the API parameters `sinceTimePeriod` / `untilTimePeriod` /
  `time`, passed as keyword arguments. Eurostat's period forms (`2015`,
  `2022-S2`, `2022-Q3`, `2022-03`, `2022-W05`, `2022-03-15`) are sent as they
  are. A date object, a timestamp or a date in figures such as `20261101` or
  `30/11/2026` is sent as its day, in the form `2026-11-01`; one that can be read
  two ways, such as `01/11/2026`, raises `ValueError`. `None` means no bound.
  Eurostat takes a day as a bound for monthly and quarterly data too, but leaves
  out a month that the day falls inside: monthly data start in March with
  `sinceTimePeriod="2026-02-15"` and end in April with
  `untilTimePeriod="2026-05-15"`. Give the month itself (`2026-02`) to include it.
- **Flags** (e.g. provisional, estimate) are attached as a `flag` field when
  present.
- **Refused requests** raise `requests.HTTPError` (`httpx.HTTPStatusError` in the
  async client). The message ends with Eurostat's own reason when the answer
  gives one, such as the name of a dimension that the dataset does not have.

## Comext (international trade)

Comext, Eurostat's database of detailed international trade in goods, has its
own endpoint (`COMEXT_BASE`) with the same JSON-stat API. `Eurostat.comext()`
returns a client for it (`AsyncEurostat.comext()` an async one); it takes the
constructor's other arguments (`lang`, `timeout`, `requests_per_second`, ...).
Every method works as on the main API, `tidy=True`, `update_csv` and the CLI
included, and Comext requests share the one-request-per-second budget with
every other client.

```python
from eurostat_client import Eurostat

cx = Eurostat.comext()

# EU monthly imports (flow 1) of CN8 27101999, lubricating and other heavy
# oils, from the United Arab Emirates and Qatar, in quantity and in euros.
df = cx.to_dataframe(
    "DS-045409",
    {
        "reporter": "EU",
        "partner": ["AE", "QA"],
        "product": "27101999",
        "flow": "1",
        "freq": "M",
        "indicators": ["QUANTITY_IN_100KG", "VALUE_IN_EUROS"],
    },
    sinceTimePeriod="2022-01",
    tidy=True,
)
#         date freq reporter partner   product flow         indicators     value  unit
# 0 2022-01-01    M       EU      AE  27101999    1  QUANTITY_IN_100KG  10246.57  <NA>
```

`DS-045409` has the dimensions `freq`, `reporter`, `partner`, `product` (CN8
codes), `flow` (`1` imports, `2` exports), `indicators` and `time` (`2025-01`).
Comext has no `unit` dimension: the measure is in `indicators`, a column of
its own in the tidy shape, and `unit` is `<NA>`. Keep `indicators` in mind when
you sum `value`, or request one indicator. `cx.dimensions("DS-045409", {...})`
lists the codes and labels of a filtered request.

Comext data comes under Eurostat's terms like the rest; see
[Data and terms](#data-and-terms) for the trade data that is not for
commercial reuse.

## Empty results and codes without data

Eurostat does not reject a filter code it has no data for. The main API drops
a code it does not know from the response; Comext keeps it as a category but
sends no value. Either way the code's rows are simply missing, and a request
where no code matches comes back empty, with HTTP 200.

The clients check each filtered dimension against the observations they got
and issue a `MissingCodesWarning` naming the codes without any, once per
request:

```python
import warnings

from eurostat_client import MissingCodesWarning

filters = {
    "reporter": "EU",
    "partner": ["AE", "EXT_EU27_2020"],
    "product": "27101999",
    "flow": "1",
    "freq": "M",
}
rows = cx.data("DS-045409", filters, sinceTimePeriod="2025-01")
# MissingCodesWarning: DS-045409: no observations for partner EXT_EU27_2020. Each is
# either not a code of this dataset or has no data for this request (period and
# other filters); the other codes' rows are returned as usual.

warnings.simplefilter("error", MissingCodesWarning)  # make it an exception
warnings.simplefilter("ignore", MissingCodesWarning)  # or silence it
```

The API does not say whether a code is unknown or just has no data for the
period and the other filters, so the warning names both cases. Codes and
dimension names are compared case-insensitively, as the API treats them.

An empty result keeps its columns: `to_dataframe` returns an empty frame with
the dimension (and label) columns and a `float64` `value` column (the tidy
shape keeps its own columns), so `df["value"]` works whether or not anything
matched.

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
uv add "eurostat-client[polars]"      # or: pip install "eurostat-client[polars]"
```

```python
pl_df = es.to_dataframe("sts_inpr_m", {"geo": "DE"}, tidy=True, as_polars=True)
```

## Incremental updates

`update_csv` keeps a CSV extract current. The first run writes the full extract;
later runs fetch the dataset again, append new observations, overwrite revised
values and flags, keep history that is no longer in the fresh pull (for example
outside a moving `sinceTimePeriod`), and return only the new or revised rows. If
nothing changed the file is left untouched. The update is wrapkit's
`update_frame`, so the same extract has the same bytes on every run, sorted by
the key with the date last. Use the same `tidy` and `include_labels` settings on
every run: a file of another shape (with or without labels, tidy or not, with a
dimension more or less) raises `wrapkit.incremental.SchemaChangeError` instead of
mixing rows. Only the `flag` column may appear or disappear. `update_extract`
updates the same way and returns wrapkit's `UpdateResult` (the counts of new and
revised rows, and `summary()`).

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
datasets concurrently, keeping at most `max_concurrency` (default 1, as
Eurostat asks) requests in flight; every request waits on the same rate limit
as the sync client, and failed requests are retried the same way (429/5xx,
backoff).

```python
import asyncio

from eurostat_client import AsyncEurostat


async def main() -> None:
    async with AsyncEurostat() as es:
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

## Request limits

Eurostat publishes no request rate for the dissemination API ([API
Statistics guide](https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-detailed-guidelines/api-statistics),
read 5 December 2026). Its [fair-use
rules](https://ec.europa.eu/eurostat/web/user-guides/data-browser/api-data-access/api-detailed-guidelines/asynchronous-api)
for big extractions count concurrent requests, requests per period and
extraction cost, give no numbers, and ask scripts to send one request at a
time.

This client sends at most **one request per second**. Every attempt waits its
turn: retries, polls and the async client's requests included. `Eurostat` and
`AsyncEurostat` in one process share that budget, and `AsyncEurostat` keeps one
request in flight by default (`max_concurrency=1`). To go slower, pass
`requests_per_second=0.5` (or less) to either client. Asking for more than one
per second raises `RateLimitError` (from `wrapkit.http`), and `None` or `0`
means the limit itself: the throttle cannot be turned off. The budget is per
process: separate processes are not coordinated, so several running at once
together go faster than one request per second.

Transient failures (HTTP 429 and 5xx, dropped connections) are retried up to
five times, backing off 0.8 s, 1.6 s, 3.2 s and so on. A numeric `Retry-After`
on a 429 or 503 is waited out in full up to two minutes; a longer one is not
retried and the error is raised.

A big extraction may be answered with `ASYNCHRONOUS_RESPONSE` (status 413:
"Your request will be treated asynchronously. Please try again later.")
instead of data. Eurostat sends no notice when it is ready, so the client asks
again every `async_poll_interval` seconds (default 60) until the data comes, or
raises `ExtractionPendingError` once it has waited `async_timeout` seconds
(default 900; `0` raises at once). Sending the same request later picks up the
prepared data. On the command line, which polls for the same 15 minutes, this is
a one-line error and exit code 1. Filtering the request keeps it small enough to
be answered at once.

## Command line

Filters and other query parameters are flags; a list of codes is written as
`'[DE,FR]'`. Leading zeros and hyphens are kept
(`--product '[01012100,01012910]'`, `--age '[Y15-24,Y15-64]'`). A code made only
of zeros, such as `00`, needs its own quotes, or it is read as the number 0:
`'["00","10"]'`.

```bash
uv run eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
uv run eurostat-client data sts_inpr_m --geo '[DE,FR]' --nace_r2 C --sinceTimePeriod 2020 --labels=False
uv run eurostat-client dimensions tran_hv_frmod --geo DE
uv run eurostat-client categories tran_hv_frmod geo --geo DE
uv run eurostat-client raw iww_go_qnave --geo DE --sinceTimePeriod 2024
uv run eurostat-client data sts_inpr_m --geo DE --nace_r2 C --tidy --limit 12
uv run eurostat-client to-parquet inpr.parquet sts_inpr_m --geo DE --tidy
uv run eurostat-client update-csv inpr.csv sts_inpr_m --geo DE --nace_r2 C
uv run eurostat-client --comext data DS-045409 --reporter EU --partner '[AE,QA]' --product 27101999 --flow 1 --freq M --indicators VALUE_IN_EUROS --sinceTimePeriod 2025-01 --tidy
uv run python -m eurostat_client --help
```

`data` and `categories` print JSON (`data --tidy` prints the tidy table);
`dimensions` prints one line per dimension. `to-parquet` and `update-csv` take
the output path first, then the dataset and the same filters as `data`, plus
`--tidy` and `--labels=False`.
`update-csv` prints a status line such as
`Added 1 new and 2 revised rows -> inpr.csv (412 rows)`.
Pass `--lang fr` before the subcommand for French labels, and `--comext`
(before or after it) to query Comext. A `MissingCodesWarning` is printed as a
`WARNING` log line on stderr.

## Logging

The library logs to the `eurostat_client` logger and stays silent until you
attach a handler. Each request (dataset and query) and its HTTP status with the
elapsed time go out at `DEBUG`; one summary line per fetch (the number of
observations) goes out at `INFO`. The API needs no key, so there is nothing to
redact. Requested codes without data are a `MissingCodesWarning` (a Python
warning, not a log record; the CLI logs it at `WARNING`). Retries go out at
`WARNING`, throttle waits at `DEBUG`, and each poll of
an asynchronous extraction at `INFO`. `update_csv` logs what it did at `INFO` (created, already up to
date, or how many rows it upserted). The async client logs the same lines, and
`httpx` logs each request URL at `INFO` on its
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
(warnings are errors) and publishes it to
<https://hmorao95.github.io/eurostat-client/> from `main`.

## Layout

<!-- docs-layout-start -->

The package follows the [layout shared by every wrapkit-based
wrapper](https://github.com/hmorao95/wrapkit#wrapper-layout): `client.py` is
the only module that makes HTTP requests and `cli.py` holds the command line
and its entry point `eurostat_client.cli:cli`.

```text
src/eurostat_client/
  __init__.py            Public package interface for `eurostat_client`.
  __main__.py            Run the command-line interface as
                         `python -m eurostat_client`.
  cli.py                 Command-line interface of `eurostat_client`, built
                         with python-fire.
  client.py              Eurostat client: the EU open statistics dissemination
                         API.
  exceptions.py          Exception and warning classes of `eurostat_client`.
  incremental.py         Helpers for incremental updates of a stored extract;
                         no HTTP.
  jsonstat.py            Unpack Eurostat's JSON-stat payloads into rows and
                         frames; no HTTP.
  missing_codes.py       Find requested codes that have no observation; no
                         HTTP.
tests/
  conftest.py            Shared pytest fixtures: an instant throttle with a
                         fresh history, and logger cleanup.
  fakes.py               Synthetic JSON-stat payloads and fake HTTP sessions
                         for the tests.
  test_cli.py            Tests for `eurostat_client.cli`; the network is faked
                         throughout.
  test_client.py         Tests for `eurostat_client.client`: the sync and async
                         clients, with faked HTTP.
  test_exceptions.py     Tests for `eurostat_client.exceptions`.
  test_incremental.py    Tests for `eurostat_client.incremental`: Parquet,
                         update_csv and new_observations.
  test_init.py           Tests for the package interface: exports and versions.
  test_jsonstat.py       Tests for `eurostat_client.jsonstat`: unpacking, tidy
                         and polars output.
  test_live.py           Live tests against the real Eurostat API (run with
                         `pytest -m live`).
  test_main.py           Tests for `python -m eurostat_client`.
  test_missing_codes.py  Tests for `eurostat_client.missing_codes`: the
                         MissingCodesWarning.
docs/                    Sphinx site.
```

<!-- docs-layout-end -->

## Development

See `AGENTS.md` for the quality gate (ruff, codespell, deptry,
interrogate, strict mypy, ty and pytest), which CI runs on every push. The tests
use a fake HTTP session and never call the API; the tests marked `live` (the
main API and Comext) are deselected by default (run them with
`uv run pytest -m live`).

In a clone, `uv sync` uses Python 3.12, set in `.python-version` (uv downloads
it if needed).

## Citation

If you use this package, please cite it (see `CITATION.cff`):

> Morão, H. (2026). *eurostat-client* (version 0.6.0). https://pypi.org/project/eurostat-client/

## Data and terms

The MIT License covers this code only, not the data. The code is MIT (see `LICENSE`).

Data: Eurostat. Its
[copyright notice](https://ec.europa.eu/eurostat/help/copyright-notice) (read
5 December 2026) allows reuse of statistical data and metadata, commercial or
not, provided the source is acknowledged. Editorial content is CC BY 4.0.

- Cite a dataset as "Source: [DOI of the Eurostat dataset], [access date]"; a
  customised extract as "Source: [Eurostat dataset datacode link], [access
  date]".
- Not for commercial reuse (non-commercial reuse is fine): data attributed to
  sources other than Eurostat; data for countries outside the EU, EFTA and the
  acceding and candidate countries (for example the United States, Japan,
  China); trade data declared by Switzerland or Liechtenstein from 1995;
  trade data declared by Austria at 8-digit CN detail. Remove these before any
  commercial reuse.

This client only retrieves the data. It is not affiliated with or endorsed by
Eurostat.
