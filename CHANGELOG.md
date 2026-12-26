# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com),
and this project adheres to [Semantic Versioning](https://semver.org).

## [Unreleased]

## [0.6.0] - 2026-12-26

### Fixed

- `update_csv` and `update_extract` refuse a stored file of another shape also in
  a run that brings the first status flag. In 0.5.0 and 0.5.1 the first `flag`
  column switched the check off for all columns, and before 0.5.0 there was no
  check: labels switched on or off were merged, and when the answer lacked a
  dimension of the file (another dataset, or one that Eurostat had changed), rows
  that differed only in that dimension replaced each other. The file now stays as
  it is and `wrapkit.incremental.SchemaChangeError` names the columns. A run in
  which a flag appears for the first time works as before.

  **Files to fetch again:** a file that an earlier version mixed has empty cells
  in part of its rows, in one of two places:
  - in the column of a dimension, such as `s_adj` or `unit`: rows are missing or
    stored twice. `update_csv` now refuses such a file: delete it and fetch it
    again;
  - in the label columns (`geo_label` empty next to `geo`): only labels are
    missing, the values are right, and updates with labels go on. Fetch the file
    again if you need all the labels.
- A tidy file is refused when the dataset has gained or lost its `unit`
  dimension. The tidy shape has a `unit` column either way, so rows without a
  unit were added next to the same periods with one. A file that this has
  happened to is recognised by `unit` cells that are empty in part of the rows.
  It is refused as well: delete it and fetch it again.
- Codes given as a set, an array, a pandas column or index, dictionary keys or a
  generator do the same as a list, in every method of `Eurostat` and
  `AsyncEurostat`. In all versions so far the async client sent them as one
  code, so `data`, `to_dataframe` and `to_dataframes` came back empty with a
  warning that blamed the codes. The sync client returned the rows, but warned
  about the text of an array or a column. An empty array or column, for which
  the sync client fetched every category, now raises `ValueError` like an empty
  list. The codes of a set are sent in alphabetical order, so that the rows do
  not come in another order in the next Python process.

  **Files to fetch again:** what was saved from the async client with such a
  selection (the file has no rows), and a CSV updated with an empty array or
  column, or one that held only `None`, as a filter: it holds categories you did
  not ask for (look for unknown codes in the filtered column).

  **Snapshots to record again:** those recorded with such a selection, by either
  client: a replay stops with `SnapshotMiss`. Those with a single code, a list or
  a tuple replay as before.
- On the command line, an extraction that Eurostat is still preparing after 15
  minutes ends in one line, `Error: Eurostat is still preparing ...`, and exit
  code 1, instead of a traceback. In Python it raises `ExtractionPendingError`
  as before.
- The error of a refused request says what Eurostat found wrong, for example
  `Dimension "NACE" is not defined`, in both clients and on the command line. It
  only gave the status, `400 Client Error: Bad Request`. The type of the error
  and its `response` are unchanged.
- The async client leaves out a parameter that is `None`, such as
  `untilTimePeriod=None`, as the sync client does. It sent the name without a
  value. A snapshot that the async client recorded with such a parameter has to
  be recorded again.

### Changed

- A date in `sinceTimePeriod`, `untilTimePeriod` or `time` that can be read two
  ways (`01/11/2026`, or a year in two digits) raises `ValueError`; it was passed
  on to Eurostat as typed. A date object, a timestamp, and a date in figures with
  one reading (`20261101`, `2026/11/1`, `30/11/2026`) are sent as the day, in the
  form `2026-11-01`; a snapshot recorded with a timestamp or such a date in figures
  has to be recorded again. Eurostat's own period forms are sent unchanged.
- A missing value (`None`, NaN, NaT or NA) among several codes raises
  `ValueError`, and so does NaN, NaT or NA as a single value. The sync client left
  a `None` out of a list and returned the rows of the other codes, so a column
  that held nothing else fetched every category; NaN was sent as the code `nan`.
  Take missing values out first, for example with `.dropna()`.

## [0.5.1] - 2026-12-24

### Fixed

- On the command line, a list of codes such as
  `--product '[01012100,01012910]'` or `--age '[Y15-24,Y15-64]'` is sent as
  separate codes. A list that held a code with a leading zero or a hyphen was
  sent as one literal code, so the command printed `[]` with a warning that
  named it. The Python functions were not affected.

## [0.5.0] - 2026-12-19

### Added

- `Eurostat.update_extract(path, dataset, filters, **kwargs)` updates a CSV
  extract like `update_csv` and returns wrapkit's `UpdateResult`: the changed
  rows, the counts of new and revised rows, the row total and `summary()`.
  `None` when the pull had no observations.

### Changed

- `update_csv` runs on wrapkit's shared update, `update_frame`, instead of
  this package's own copy. What it adds, keeps and returns is unchanged, but:
  - the CSV is written through `wrapkit.io.write_frame`, so the same extract
    has the same bytes on every run and operating system (`\n` line endings),
    and it is sorted by the key with the date last from the first run on (the
    first run used to keep the fetch order);
  - a stored file of another shape (labels switched on or off, the tidy shape
    against the default one) raises `wrapkit.incremental.SchemaChangeError`
    instead of being merged; a `flag` column appearing or disappearing is
    still a revision;
  - the CLI's `update-csv` prints wrapkit's status line (`Created x.csv with 5
    rows`, `x.csv is up to date (5 rows)`, `Added 1 new and 1 revised rows ->
    x.csv (6 rows)`) instead of `Wrote N new/revised rows -> x.csv`.
- Require wrapkit 0.11 (`wrapkit>=0.11,<0.12`), for `update_frame`.
- Require wrapkit 0.10 (`wrapkit>=0.10,<0.11`). Every answer the client receives is now recorded with its time and hashes, the client can record and replay snapshots, and files written through `wrapkit.io.write_frame` are now the same bytes on every run and OS (CSV with `\n` line endings).
- Every import carries a comment on what the module uses it for, and every
  docstring summary starts with "This module", "This class", "This method" or
  "This function".
- Require wrapkit 0.9 (`wrapkit>=0.9,<0.10`).
- Require wrapkit 0.8 (`wrapkit>=0.8,<0.9`).
- `Eurostat` and `AsyncEurostat` are built on wrapkit's `BaseClient` and
  `AsyncBaseClient` (`wrapkit.client`, wrapkit 0.7), which now provide the
  session handling, the User-Agent, the timeout, the throttle (still
  `RATE_LIMIT`, one budget for both clients) and the retries. The
  constructors, methods, return values, exceptions, log lines and the CLI are
  unchanged. Small differences:
  - `repr()` shows the endpoint, the language and the timeout, for example
    `Eurostat(base='https://...', lang='en', timeout=90)`;
  - a transport error is re-raised as the same `requests` or `httpx` type,
    without the original error chained as its cause;
  - the User-Agent is sent with each request instead of being set on the
    session the client makes (whose `headers` now hold requests' default); a
    `session` (or async `client`) passed in that sets its own User-Agent,
    such as one from `build_session()`, keeps it, but one that does not now
    sends `eurostat-client/1.0 (+public-data)` (or the async `user_agent`)
    instead of `python-requests/...` or `python-httpx/...`;
  - `Eurostat` can be used as a context manager and has `close()`, which
    closes a session it created; `session` and `throttle` are now read-only
    properties (`base` can still be assigned), and both clients gain
    `user_agent`, `retries` and `base_url` attributes (`AsyncEurostat` also a
    `session` property);
  - `AsyncEurostat` creates its `httpx.AsyncClient` (which follows redirects)
    with the object instead of on first use, and once closed by `aclose()` or
    `async with` the object cannot send again (it used to open a new client);
  - `Eurostat(base="")` falls back to `BASE` instead of requesting
    `/<dataset>`.
- Require wrapkit 0.7 (`wrapkit>=0.7,<0.8`).
- Require wrapkit 0.6 (`wrapkit>=0.6,<0.7`).

## [0.4.1] - 2026-12-14

### Security

- Requires wrapkit 0.5 (was 0.4.0 or later), which carries wrapkit 0.4.1's
  security fixes. Excel output stored text starting with `=` from the API as a
  live formula, which ran when the file was opened; it is now stored as text.
  A key logged by a child logger reached the console and `--log-file`
  unmasked. An unexpected CLI error printed its traceback, with any key in a
  URL, in clear; it is now masked and exits 1.

## [0.4.0] - 2026-12-12

### Added

- Comext support. `COMEXT_BASE` is the endpoint of Comext, Eurostat's detailed
  international trade database (e.g. `DS-045409`, EU trade by CN8 product).
  `Eurostat.comext()` and `AsyncEurostat.comext()` return a client for it, and
  the CLI takes `--comext` (before or after the command). Comext speaks the
  same JSON-stat API, so every method works on it unchanged, and its requests
  share the one-request-per-second budget. New README section "Comext
  (international trade)" with a CN8 example.
- `MissingCodesWarning`: a filter code with no observation in the response is
  now reported instead of vanishing. Eurostat answers HTTP 200 either way: the
  main API drops an unknown code from the categories, Comext keeps it there
  (with its label) but sends no value. The warning names each such code by
  dimension, once per request, and points at the caller's line; when nothing
  matched at all it says so. Codes and dimension names are compared
  case-insensitively, as the API treats them. The CLI logs it at `WARNING`;
  `warnings.simplefilter("error", MissingCodesWarning)` makes it an exception.
  New README section "Empty results and codes without data".

### Changed

- The documentation is published to GitHub Pages, at
  <https://hmorao95.github.io/eurostat-client/>: the Docs workflow deploys the
  site on pushes to `main` instead of keeping it as a run artifact.
- Code moved to the standard wrapper layout: `core.py` is split into
  `cli.py` (the CLI), `client.py` (`Eurostat`, `AsyncEurostat`,
  `build_session`), `exceptions.py` (`ExtractionPendingError`,
  `MissingCodesWarning`), `jsonstat.py`, `incremental.py` and
  `missing_codes.py`, and `__version__` is defined in
  `eurostat_client/__init__.py`. The console script now targets
  `eurostat_client.cli:cli`, which also writes UTF-8 when its output is
  piped. Public imports from `eurostat_client` are unchanged;
  `eurostat_client.core` is gone.
- Contributor tooling only: `CLAUDE.md` now just points to `AGENTS.md`, which
  gains "Writing for human readers" and "Code review" sections; an
  `.editorconfig` and a pull-request template are added. The pre-commit hooks
  are pinned to commit SHAs and also validate `pyproject.toml`, check `uv.lock`
  and lint the workflows (zizmor, actionlint, check-github-workflows).

### Fixed

- An empty result in the default shape (`to_dataframe` without `tidy`, and the
  writers built on it) is now an empty frame with the dimension and label
  columns and a `float64` `value` column, instead of a frame without columns,
  so `df["value"]` no longer raises `KeyError` when the filters match nothing.
  The tidy shape already kept its columns.

### Security

- The workflows pin every action to a commit SHA, check out without keeping
  the token, and run with read-only permissions unless a job needs more.
  Dependabot waits seven days before proposing a new release.

## [0.3.0] - 2026-12-06

### Added

- `RATE_LIMIT`: both clients keep to one request per second. Eurostat publishes
  no number, so this is the client's choice; its fair-use rules ask scripts to
  send one request at a time. Every attempt waits its turn (retries, polls,
  async requests), and `Eurostat` and `AsyncEurostat` share one budget per
  process. A `requests_per_second` argument on both clients can only slow it
  down; asking for more raises `wrapkit.http.RateLimitError`, and `None` or `0`
  means the limit. See the new README section "Request limits".
- An `ASYNCHRONOUS_RESPONSE` answer (status 413, "try again later") is asked
  again every `async_poll_interval` seconds (default 60) through the throttle;
  after `async_timeout` seconds of waiting (default 900) the new
  `ExtractionPendingError` is raised. Before, the 413 was raised as an HTTP
  error at once (or, with HTTP 200, the warning was returned as a payload).

### Changed

- Renamed to `eurostat-client` (was `eurostat-api`): the PyPI distribution, the repository. The import package stays `eurostat_client`.
- Published to PyPI as `eurostat-client`; wrapkit now comes from PyPI
  (`wrapkit>=0.4,<0.5`).
- **Breaking:** Python 3.12 is now the minimum supported version (3.10
  reached end of life in October 2026); 3.10 and 3.11 users keep the last
  release that supports them.
- Lock refreshed; soupsieve 4.x (security fixes).
- README: the licence section is now "Data and terms". It says the MIT
  License covers the code only, not the data, and gives the provider's
  terms (read 5 December 2026), the credit wording and the restrictions
  that matter.
- Requests used to be sent with no spacing at all; they are now throttled as
  above.
- `AsyncEurostat`'s default `max_concurrency` is 1 (was 4), as Eurostat asks.
  Pass a higher value to overlap requests; they are still spaced one second
  apart.
- Retries now use wrapkit's `get_with_retries` / `aget_with_retries` instead of
  a urllib3 `Retry` adapter (sync) and an own loop (async). Each retry waits on
  the throttle; the first retry waits 0.8 s instead of none; a numeric
  `Retry-After` is honoured in full up to two minutes, and a longer one is not
  retried (it used to be waited out however long). Retry warnings go to the
  `eurostat_client` logger instead of urllib3's.
- `build_session()` no longer mounts a retrying adapter; it only sets the
  User-Agent.
- `urllib3` is no longer a direct dependency.

## [0.2.4] - 2026-12-01

### Changed

- wrapkit is now pinned at
  [v0.2.10](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.10) (was
  v0.2.9). Its only fix is to wrapkit's disk cache, and this package has no
  cache, so nothing changes here.

### Fixed

- An empty filter list (`geo=[]`, or `--geo '[]'` on the CLI) now raises
  `ValueError` instead of being dropped by the HTTP layer, which fetched every
  category of that dimension.
- The tidy shape now raises `ValueError` naming any time code it cannot turn
  into a date, instead of giving those rows a missing (`NaT`) date under which
  distinct periods shared one key in `update_csv`. The default shape keeps the
  codes and is unaffected.
- A bare `--labels` on the CLI no longer swallows the next argument (e.g.
  `data --labels <dataset>` lost the dataset); it is bound like `--tidy`.

## [0.2.3] - 2026-11-18

### Changed

- wrapkit is now pinned at
  [v0.2.9](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.9) (was
  v0.2.6). Its fixes since then are in parts this package does not use, so
  nothing changes here. The v0.2.9 security fixes mask API keys in logs and
  in the CLI's error line (Eurostat needs no key, and this package installs
  no `RedactFilter`) and harden wrapkit's disk cache (this package has no
  cache). The v0.2.8 change to `snake` does not reach the columns either:
  they come from this package's own `_snake`, and Eurostat's dimension ids
  are ASCII.

### Fixed

- `update_csv` and `new_observations` no longer crash with "not enough values
  to unpack" when the fresh pull is empty (HTTP 200 with no observations, e.g.
  polling before new data exists). They now return no new rows and leave the
  stored CSV untouched.
- An empty first `update_csv` run no longer writes a CSV without columns, which
  made every later run fail with `EmptyDataError` until the file was deleted.
  Nothing is written now, so the next pull with data is a normal first run; a
  stored CSV without columns left by an earlier version counts as no prior
  extract.
- On Windows, a clone whose path has non-ASCII characters (such as
  `C:\Users\João\...`) left `eurostat_client` unimportable when `uv sync` built
  the environment on Python 3.10 or 3.11, which read the editable install's
  `.pth` file in the ANSI code page. The development environment now defaults
  to Python 3.12 (`.python-version`), which reads it as UTF-8.

## [0.2.2] - 2026-11-04

### Changed

- wrapkit is now pinned at v0.2.6 (was v0.2.1). Its fixes since then are in
  parts this package does not use, so nothing changes here.

### Fixed

- `update_csv` and `new_observations` treat a zero-byte stored CSV as no
  prior extract. They used to raise `EmptyDataError`, because this package
  reads its stored CSV itself.

## [0.2.1] - 2026-11-03

### Changed

- `.gitignore` now also ignores LaTeX build files (`*.aux`, `*.log`,
  `*.synctex.gz`, `*.fdb_latexmk` and the like) and Jupyter checkpoints
  (`.ipynb_checkpoints/`). No change to the package.

## [0.2.0] - 2026-11-03

### Changed

- wrapkit pin moved from v0.2.0 to [v0.2.1](https://github.com/hmorao95/wrapkit/releases/tag/v0.2.1):
  log lines mask registered secrets longest first, so a secret that
  contains another is never masked in pieces. No other change here.
- The shared plumbing now comes from
  [`wrapkit`](https://github.com/hmorao95/wrapkit) v0.2.0, a new runtime
  dependency installed from GitHub by tag: the package logger, the CLI's
  console/file logging and its `main()` error handling, polars conversion and
  Parquet writing. `fire` and `colorlog` arrive through it. The public API,
  outputs and messages are unchanged.
- Because wrapkit depends on them, pandas (`>=2.2`, already the floor of the
  `pandas` and `polars` extras) and pyarrow are now always installed. pandas is
  still imported only by the DataFrame methods.
- A bare `--tidy` now works in any position, including right before the
  dataset code (`eurostat-client data --tidy sts_inpr_m --geo DE`); before, it
  took the next word as its value. Write `--tidy=False` rather than
  `--tidy False` to switch it off.
- `pre-commit` is no longer a dev dependency: run the hooks with
  `uvx pre-commit` (for example `uvx pre-commit install`). This drops
  `virtualenv` and `filelock` from `uv.lock`; filelock has no patched release
  for Python 3.10.

## [0.1.0] - 2026-11-01

The first versioned release, 0.1.0. It turns the single-file module into an
installable, typed package with a command-line interface, tests and CI.

### Added

- Opt-in tidy output: `to_dataframe(..., tidy=True)` returns exactly `date`
  (period start, `datetime64[ns]`), one string column per dimension code, `value`
  (`float64`) and `unit` (the `unit` dimension's code, `<NA>` without one),
  sorted by dimensions, unit and date. The default output is unchanged.
- Opt-in polars output: `as_polars=True` on `to_dataframe` and `to_dataframes`,
  with a new `polars` extra.
- `Eurostat.update_csv` and `Eurostat.new_observations`: incremental CSV
  extracts that append new observations, overwrite revised values and flags and
  keep older history.
- `Eurostat.to_parquet`; `pyarrow` joins the `pandas` extra.
- `Eurostat.to_dataframes` and the async client `AsyncEurostat` (also
  `Eurostat.AsyncAPI`), built on `httpx` (a new dependency), which fetches
  several datasets concurrently under a `max_concurrency` limit and retries
  like the sync session.
- CLI: `data --tidy`, `to-parquet` and `update-csv`.
- A Sphinx documentation site in `docs/` (PyData theme, MyST Markdown):
  installation, usage, an autodoc API reference, a glossary and the changelog.
  A new `docs` dependency group provides Sphinx, the theme and MyST;
  `.github/workflows/docs.yml` builds it on every push and pull request
  (warnings are errors) and uploads the HTML as a `docs-html` artifact. It is
  not deployed.

### Changed

- Renamed the repository from `eurostat-client` to `eurostat-api` and the
  distribution from `eurostat-client` to `eurostat-api`. The import name
  (`eurostat_client`) and the CLI command (`eurostat-client`) are unchanged.
  GitHub redirects the old URLs.
- **Breaking: the import name is now `eurostat_client`.** The client was a
  top-level module, `eurostat.py`, imported as `eurostat`, which clashes with the
  unrelated [`eurostat`](https://pypi.org/project/eurostat/) package on PyPI.
  Replace `from eurostat import Eurostat` with
  `from eurostat_client import Eurostat`. No `eurostat` alias is shipped, because
  installing one would shadow or be shadowed by that package. `Eurostat`, its
  methods and `build_session` are otherwise unchanged.
- **Breaking: the command line.** `python eurostat.py DATASET --filter geo=DE
  --dims --limit N` is replaced by a python-fire CLI, installed as the
  `eurostat-client` console script and runnable as `python -m eurostat_client`:
  `eurostat-client data DATASET --geo DE --limit N` and
  `eurostat-client dimensions DATASET --geo DE`. Repeating a dimension in the old
  `--filter` flag crashed; a list is now written as `--geo '[DE,FR]'`.
- The code lives in a `src/eurostat_client/` package (`core.py`, re-exported by
  `__init__.py`), with a `py.typed` marker.
- Dependencies are declared in `pyproject.toml` (built with hatchling) instead of
  `requirements.txt`; pandas is the optional `pandas` extra. `urllib3` is now a
  declared dependency, since `Retry` is imported from it directly, and the
  fallback import through `requests.packages` is gone.
- `Eurostat.to_dataframe()` is annotated as returning a `pandas.DataFrame`, and
  its missing-pandas error names the extra to install.
- CI fails when test coverage drops below 97%: `fail_under = 97` in
  `[tool.coverage.report]`, which `uv run pytest` enforces (coverage was
  99.77% when the threshold was set).

### Added

- Logging: the library now logs to the `eurostat_client` logger (silent by
  default via a `NullHandler`). Each request and its HTTP status with elapsed
  time are logged at DEBUG; a summary per fetch (number of observations) at INFO.
- CLI flags `--log-level` (colored console output on stderr, via `colorlog`) and
  `--log-file` (appends a full DEBUG log with timestamps), accepted with any
  command. On a failed command the traceback goes to the log.
- CLI subcommands `data`, `dimensions`, `categories` (one dimension's
  `code -> label` map) and `raw` (the JSON-stat payload), with a `--lang` option.
- Google-style docstrings and full type annotations, checked by strict mypy and ty.
- An offline test suite with a fake HTTP session, covering the JSON-stat
  unpacking, the request parameters, HTTP errors, `dimensions`,
  `to_dataframe` and the CLI. A `live` test against the real API is deselected
  by default.
- A test that the version agrees across `pyproject.toml`, `CITATION.cff` and the
  README citation.
- Quality gate and tooling: ruff (lint and format), codespell, deptry,
  interrogate, mypy, ty, pytest with coverage, pre-commit hooks, and GitHub
  Actions workflows for CI and publishing.
- `CHANGELOG.md`, `CITATION.cff`, `AGENTS.md` and `CLAUDE.md`; a uv lock file.

### Removed

- `requirements.txt` (replaced by `pyproject.toml` and `uv.lock`).

[Unreleased]: https://github.com/hmorao95/eurostat-client/compare/v0.6.0...HEAD
[0.6.0]: https://github.com/hmorao95/eurostat-client/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/hmorao95/eurostat-client/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/hmorao95/eurostat-client/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/hmorao95/eurostat-client/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/hmorao95/eurostat-client/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/hmorao95/eurostat-client/compare/v0.2.4...v0.3.0
[0.2.4]: https://github.com/hmorao95/eurostat-client/compare/v0.2.3...v0.2.4
[0.2.3]: https://github.com/hmorao95/eurostat-client/compare/v0.2.2...v0.2.3
[0.2.2]: https://github.com/hmorao95/eurostat-client/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/hmorao95/eurostat-client/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/hmorao95/eurostat-client/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/hmorao95/eurostat-client/releases/tag/v0.1.0
