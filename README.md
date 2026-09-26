# eurostat-client

A generic Python client for the **Eurostat dissemination API** (EU open
statistics). It works for any dataset code, fetches the JSON-stat response, and
unpacks it into tidy per-observation rows with every dimension decoded to both
code and label.

Eurostat returns observations as a single flattened array indexed row-major over
the dataset's dimensions. This client unravels that index back into each
dimension's category, so instead of a packed array you get rows like
`{"geo": "DE", "geo_label": "Germany", "time": "2022-Q3", "value": 118.4}`.

## Install

```
pip install requests          # required
pip install pandas            # optional: enables to_dataframe()
```

Copy `eurostat.py` into your project, or add this repo as a dependency.

## Quick start

```python
from eurostat import Eurostat

es = Eurostat()

# Filters map a dimension to a code or a list of codes (repeated query keys)
rows = es.data("iww_go_qnave", {"geo": "DE", "freq": "Q", "unit": "THS_T"})
rows = es.data("sts_inpr_m", {"geo": ["DE", "FR"], "nace_r2": "C", "s_adj": "CA"})

# Restrict the time range with the API's own parameters
recent = es.data("sts_inpr_m", {"geo": "DE", "nace_r2": "C"},
                 sinceTimePeriod="2015", untilTimePeriod="2024")

# Inspect a dataset's dimensions and their code -> label maps
dims = es.dimensions("tran_hv_frmod", {"geo": "DE"})
for dim, meta in dims.items():
    print(dim, meta["label"], len(meta["categories"]))

# Raw JSON-stat, or a DataFrame
payload = es.dataset_json("iww_go_qnave", {"geo": "DE"})
df = es.to_dataframe("sts_inpr_m", {"geo": "DE", "nace_r2": "C"})
```

CLI:

```
python eurostat.py iww_go_qnave --filter geo=DE --filter freq=Q --filter unit=THS_T
python eurostat.py tran_hv_frmod --filter geo=DE --dims
```

## Notes

- **Codes and labels.** Every observation carries each dimension's code plus a
  `<dim>_label`. Pass `include_labels=False` to omit the labels.
- **Filtering keeps requests small.** Eurostat rejects requests whose result would
  exceed its cell limit; filter by `geo`, `unit`, time, etc. to stay under it.
- **Time range** uses the API parameters `sinceTimePeriod` / `untilTimePeriod` /
  `time`, passed as keyword arguments.
- **Flags** (e.g. provisional, estimate) are attached as a `flag` field when
  present.

## Licences

- **Code:** MIT (see `LICENSE`).
- **Data:** Eurostat data is generally free to reuse with attribution; see the
  Eurostat copyright notice. This client only retrieves it.

Not affiliated with or endorsed by Eurostat.
