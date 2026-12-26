# Glossary

```{glossary}
dataset code
  Eurostat's identifier for a dataset, e.g. `sts_inpr_m` (industrial
  production, monthly) or `iww_go_qnave` (inland waterway goods transport).
  Every client method takes one as its first argument.

JSON-stat
  The response format of the dissemination API: dimension metadata plus one
  flattened array of values indexed row-major over the dimensions. The client
  unravels that index into one row per observation. See
  {py:meth}`~eurostat_client.Eurostat.dataset_json` for the raw payload.

Comext
  Eurostat's database of detailed international trade in goods (for example
  `DS-045409`, EU trade by CN8 product, partner and flow). It has its own
  endpoint with the same API; {py:meth}`~eurostat_client.Eurostat.comext`
  returns a client for it.

dimension
  An axis of a dataset, such as `geo`, `freq`, `unit`, `nace_r2` or `time`.
  Each has categories (codes with labels), listed by
  {py:meth}`~eurostat_client.Eurostat.dimensions`.

filter
  A dict mapping a dimension to a code or a list of codes, e.g.
  `{"geo": ["DE", "FR"], "nace_r2": "C"}`. A list, or any other collection of
  codes, becomes repeated query keys.
  Filtering keeps a request under Eurostat's cell limit.

label
  The human-readable name of a dimension code (`DE` is `Germany`), returned in
  a `<dim>_label` field next to the code, in the client's language (`en`, `fr`
  or `de`).

flag
  An observation's status, such as provisional or estimate, attached as a
  `flag` field when present.

time period
  Eurostat's period label, whose format follows the frequency (`2022`,
  `2022-S2`, `2022-Q3`, `2022-03`, `2022-W05`). The tidy shape parses it into a
  `date` column (the period start). Ranges are set with `sinceTimePeriod`,
  `untilTimePeriod` or `time`.

tidy shape
  The opt-in DataFrame layout (`tidy=True`) shared with the sibling wrappers:
  `date`, one column per dimension code, `value` and `unit`.
```
