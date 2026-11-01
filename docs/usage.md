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
- **Filtering keeps requests small.** Eurostat rejects requests whose result
  would exceed its cell limit; filter by `geo`, `unit`, time, etc. to stay under
  it.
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

{py:meth}`~eurostat_client.Eurostat.update_csv` keeps a CSV extract current.
The first run writes the full extract; later runs fetch the dataset again,
append new observations, overwrite revised values and flags, keep history that
is no longer in the fresh pull (for example outside a moving
`sinceTimePeriod`), and return only the new or revised rows. If nothing changed
the file is left untouched.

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

The sync client has the same
{py:meth}`~eurostat_client.Eurostat.to_dataframes`, fetching one dataset after
another.

## Retries

Transient failures (HTTP 429 and 5xx) are retried with exponential backoff. The
sync client's `requests` session comes from
{py:func}`~eurostat_client.build_session`, which mounts the retry policy and
sets a User-Agent; the async client retries the same statuses.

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

## Command line

The `eurostat-client` command is generated with
[python-fire](https://github.com/google/python-fire). Filters and other query
parameters are flags; a list of codes is written as `'[DE,FR]'`.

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
`--tidy` and `--labels=False`. Pass `--lang fr` before the subcommand for French
labels.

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
