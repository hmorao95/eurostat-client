# Installation

Requires Python 3.12 or newer.

Install from PyPI:

```bash
uv add eurostat-api      # in a uv project
pip install eurostat-api  # or with pip
```

To work on a clone of the source:

```bash
git clone https://github.com/hmorao95/eurostat-api.git
cd eurostat-api
uv sync
```

With the optional pandas support:

```bash
uv add "eurostat-api[pandas]"      # or: pip install "eurostat-api[pandas]"
```

## Extras

| Extra | Adds | Needed for |
|---|---|---|
| `pandas` | pandas, pyarrow | {py:meth}`~eurostat_client.Eurostat.to_dataframe`, `tidy=True`, {py:meth}`~eurostat_client.Eurostat.update_csv`, {py:meth}`~eurostat_client.Eurostat.to_parquet` |
| `polars` | pandas, polars, pyarrow | `as_polars=True` |

The plain-dict methods ({py:meth}`~eurostat_client.Eurostat.data`,
{py:meth}`~eurostat_client.Eurostat.dimensions`,
{py:meth}`~eurostat_client.Eurostat.dataset_json`) need no extra. pandas and
pyarrow are installed in any case, as dependencies of
[wrapkit](https://pypi.org/project/wrapkit/), the shared helper package.

## No API key

The Eurostat dissemination API is public: no key or account is needed.

## Import name

The distribution is `eurostat-api`, but the import name is `eurostat_client`
(the command-line tool is `eurostat-client`). The client used to be a single
module imported as `eurostat`, which clashes with the unrelated
[`eurostat`](https://pypi.org/project/eurostat/) package on PyPI; replace
`from eurostat import Eurostat` with `from eurostat_client import Eurostat`.
