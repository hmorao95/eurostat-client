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
- Returns plain dicts, or a pandas DataFrame with the optional `pandas` extra.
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

## Command line

Filters and other query parameters are flags; a list of codes is written as
`'[DE,FR]'`.

```bash
uv run eurostat-client data iww_go_qnave --geo DE --freq Q --unit THS_T --limit 8
uv run eurostat-client data sts_inpr_m --geo '[DE,FR]' --nace_r2 C --sinceTimePeriod 2020 --labels=False
uv run eurostat-client dimensions tran_hv_frmod --geo DE
uv run eurostat-client categories tran_hv_frmod geo --geo DE
uv run eurostat-client raw iww_go_qnave --geo DE --sinceTimePeriod 2024
uv run python -m eurostat_client --help
```

`data` and `categories` print JSON; `dimensions` prints one line per dimension.
Pass `--lang fr` before the subcommand for French labels.

## Logging

The library logs to the `eurostat_client` logger and stays silent until you
attach a handler. Each request (dataset and query) and its HTTP status with the
elapsed time go out at `DEBUG`; one summary line per fetch (the number of
observations) goes out at `INFO`. The API needs no key, so there is nothing to
redact. Retries of transient errors happen inside `urllib3`, which logs them on
its own loggers.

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

## Development

See [AGENTS.md](AGENTS.md) for the quality gate (ruff, codespell, deptry,
interrogate, strict mypy, ty and pytest), which CI runs on every push. The tests
use a fake HTTP session and never call the API; the one test marked `live` is
deselected by default (run it with `uv run pytest -m live`).

## Citation

If you use this package, please cite it (see [CITATION.cff](CITATION.cff)):

> Morão, H. (2026). *eurostat-api* (version 0.1.0). https://github.com/hmorao95/eurostat-api

## License

- **Code:** MIT (see [LICENSE](LICENSE)).
- **Data:** Eurostat data is generally free to reuse with attribution; see the
  Eurostat copyright notice. This client only retrieves it.

Not affiliated with or endorsed by Eurostat.
