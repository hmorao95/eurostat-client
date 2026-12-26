# Usage

## Fetch a dataset

Every method takes a dataset code and a dict of filters that maps a dimension
to a code or a list of codes. {py:meth}`~eurostat_client.Eurostat.data` returns
one dict per observation; {py:meth}`~eurostat_client.Eurostat.dimensions` lists
a dataset's dimensions and their `code -> label` maps;
{py:meth}`~eurostat_client.Eurostat.dataset_json` returns the raw JSON-stat; and
{py:meth}`~eurostat_client.Eurostat.to_dataframe` returns a pandas DataFrame
(needs the `pandas` extra).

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

- **Codes and labels.** Every observation carries each dimension's code plus a
  `<dim>_label`. Pass `include_labels=False` to omit the labels. Labels follow
  the client language (`Eurostat(lang="fr")`; `en`, `fr` or `de`).
- **Several codes** may be a list, a tuple, a set, an array, a pandas column or
  index, or a generator, in every method of both clients. Repeated codes of a
  column are sent once and the codes of a set in alphabetical order. An empty
  collection raises `ValueError` instead of fetching every category, and so
  does a missing value in it (use `.dropna()` on a pandas column).
- **Filtering keeps requests small.** Eurostat rejects requests whose result
  would exceed its cell limit; filter by `geo`, `unit`, time, etc. to stay under
  it.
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
own endpoint ({py:data}`~eurostat_client.COMEXT_BASE`) with the same JSON-stat
API. {py:meth}`Eurostat.comext() <eurostat_client.Eurostat.comext>` returns a
client for it ({py:meth}`AsyncEurostat.comext()
<eurostat_client.AsyncEurostat.comext>` an async one); it takes the
constructor's other arguments. Every method works as on the main API, and
Comext requests share the one-request-per-second budget with every other
client.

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
```

`DS-045409` has the dimensions `freq`, `reporter`, `partner`, `product` (CN8
codes), `flow` (`1` imports, `2` exports), `indicators` and `time` (`2025-01`).
Comext has no `unit` dimension: the measure is in `indicators`, a column of its
own in the tidy shape, and `unit` is `<NA>`. On the command line, pass
`--comext`.

## Empty results and codes without data

Eurostat does not reject a filter code it has no data for. The main API drops
a code it does not know from the response; Comext keeps it as a category but
sends no value. The clients check each filtered dimension against the
observations they got and issue a
{py:class}`~eurostat_client.MissingCodesWarning` naming the codes without any
(an unknown code, or a valid one with no data for the request: the API does not
tell them apart). Make it an error with
`warnings.simplefilter("error", MissingCodesWarning)`, or silence it with
`"ignore"`.

An empty result keeps its columns: `to_dataframe` returns an empty frame with
the dimension (and label) columns and a `float64` `value` column, so
`df["value"]` works whether or not anything matched.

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

{py:meth}`~eurostat_client.Eurostat.update_csv` keeps a CSV extract current.
The first run writes the full extract; later runs fetch the dataset again,
append new observations, overwrite revised values and flags, keep history that
is no longer in the fresh pull (for example outside a moving
`sinceTimePeriod`), and return only the new or revised rows. If nothing changed
the file is left untouched. The update is wrapkit's `update_frame`, so the same
extract has the same bytes on every run, sorted by the key with the date last.
Use the same `tidy` and `include_labels` settings on every run: a file of
another shape (with or without labels, tidy or not, with a dimension more or
less) raises `wrapkit.incremental.SchemaChangeError` instead of mixing rows.
Only the `flag` column may appear or disappear.
{py:meth}`~eurostat_client.Eurostat.update_extract` updates the same way and
returns wrapkit's `UpdateResult` (the counts of new and revised rows, and
`summary()`).

```python
changed = es.update_csv("inpr_de.csv", "sts_inpr_m", {"geo": "DE", "nace_r2": "C"})
changed = es.update_csv("inpr_tidy.csv", "sts_inpr_m", {"geo": "DE"}, tidy=True)

# The file-free building block: only the rows missing from what you hold.
new = es.new_observations(old_frame_or_csv_path, "sts_inpr_m", {"geo": "DE"})
```

A row is identified by its dimension codes, including `time` and `unit` (in the
tidy shape: `date`, the dimension columns and `unit`); labels never count. Use
the same `tidy` setting the extract was made with.

## Parquet

```python
es.to_parquet("inpr.parquet", "sts_inpr_m", {"geo": "DE"}, tidy=True)
```

Parquet needs `pyarrow`, which is part of the `pandas` extra.

## Async

{py:class}`~eurostat_client.AsyncEurostat` (also `Eurostat.AsyncAPI`) mirrors
the read methods over [httpx](https://www.python-httpx.org/), with the same
arguments and output.
{py:meth}`~eurostat_client.AsyncEurostat.to_dataframes` fetches several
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

The sync client has the same
{py:meth}`~eurostat_client.Eurostat.to_dataframes`, fetching one dataset after
another.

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
raises {py:class}`~eurostat_client.ExtractionPendingError` once it has waited `async_timeout` seconds
(default 900; `0` raises at once). Sending the same request later picks up the
prepared data. On the command line, which polls for the same 15 minutes, this is
a one-line error and exit code 1. Filtering the request keeps it small enough to
be answered at once.

The limit is {py:data}`eurostat_client.RATE_LIMIT`. The retries are
`wrapkit`'s, so each attempt waits on the throttle. A `requests` session from
{py:func}`~eurostat_client.build_session` only sets the User-Agent; pass one as
`session` to send another User-Agent.

## Logging

The library logs to the `eurostat_client` logger and stays silent until you
attach a handler. Each request (dataset and query) and its HTTP status with the
elapsed time go out at `DEBUG`; one summary line per fetch (the number of
observations) goes out at `INFO`. The API needs no key, so there is nothing to
redact. Retries go out at `WARNING`, throttle waits at `DEBUG`, and each poll of
an asynchronous extraction at `INFO`. `update_csv` logs what it did at `INFO` (created, already up to
date, or how many rows it upserted). The async client logs the same lines, and
`httpx` logs each request URL at `INFO` on its
own logger (nothing secret is in it).

```python
import logging

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s")
logging.getLogger("eurostat_client").setLevel(logging.INFO)
```

## Command line

The `eurostat-client` command is generated with
[python-fire](https://github.com/google/python-fire). Filters and other query
parameters are flags; a list of codes is written as `'[DE,FR]'`. Leading zeros and
hyphens are kept (`--product '[01012100,01012910]'`, `--age '[Y15-24,Y15-64]'`).
A code made only of zeros, such as `00`, needs its own quotes, or it is read as
the number 0: `'["00","10"]'`.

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
`--tidy` and `--labels=False`; `update-csv` prints a status line such as
`Added 1 new and 2 revised rows -> inpr.csv (412 rows)`. Pass `--lang fr` before the subcommand for French
labels, and `--comext` (before or after it) to query Comext. A
`MissingCodesWarning` is printed as a `WARNING` log line on stderr.

Two logging flags work with any command (before or after it):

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
