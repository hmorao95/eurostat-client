# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`eurostat-api` is a small, typed, generic Python client for the Eurostat
dissemination API (EU open statistics). For any dataset code it fetches the
JSON-stat response and unpacks the flattened value array into tidy
per-observation rows, decoding every dimension to code and label and attaching
status flags. It also lists a dataset's dimensions, returns an optional pandas
DataFrame, and has a python-fire CLI.

Layout:

- `src/eurostat_client/`: the package (`core.py` is the whole implementation;
  `__init__.py` re-exports; `__main__.py` enables `python -m`; `py.typed`).
- `tests/`: network-mocked pytest suite (no API calls by default).

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
pinned by git tag in `pyproject.toml`: the package logger, CLI logging
(`_configure_logging` still validates the level itself, so a numeric
`--log-level` gets the same message), the `main()` runner, polars conversion,
Parquet writing, and the HTTP layer (`RateLimit`, `Throttle`/`AsyncThrottle`,
`get_with_retries`/`aget_with_retries`). Fix shared bugs there, release a tag,
then bump the pin here. These stay here because wrapkit's versions behave
differently: the tidy reshaping (`_to_tidy` sorts by dimensions, then `unit`,
then date); Eurostat time-code parsing (`_period_start`: semesters, ISO weeks,
days, `None` for unknown codes); `_snake`; and the incremental helpers
(`update_csv` / `new_observations`: text keys via `astype(str)`, numeric
revision comparison, labels excluded from the key, date-last sort).

The import name is `eurostat_client`. Do not rename it to `eurostat`: that name
belongs to an unrelated package on PyPI.

## Setup

Managed with [uv](https://docs.astral.sh/uv/). One command:

```bash
uv sync
```

`.python-version` pins the local environment to Python 3.12, the oldest version
that reads `.pth` files as UTF-8. On Windows, 3.10 and 3.11 read them in the
ANSI code page, so the editable install breaks when the clone's path has
non-ASCII characters and `import eurostat_client` fails. The supported floor is
still 3.10: CI runs the checks there by setting `UV_PYTHON` for the job. Keep
that variable. A `--python` flag on `uv sync` alone does not hold, because the
next `uv run` reads `.python-version` and rebuilds `.venv` on 3.12.

To test 3.10 or 3.11 locally, use a separate environment with `src` on the
path, e.g.
`UV_PROJECT_ENVIRONMENT=$LOCALAPPDATA/Temp/eurostat-api310 PYTHONPATH=src uv run -p 3.10 pytest`.

Run anything through `uv run` (the console script lives in `.venv`):

```bash
uv run eurostat-client dimensions tran_hv_frmod --geo DE
uv run python -m eurostat_client --help
```

The Eurostat API is public and needs no key or account. There are no secrets in
this project; if one is ever needed, read it from an environment variable and
never write it to a file, a log or a test.

## Quality gate (must pass before every commit)

CI runs exactly these; run them locally first:

```bash
uv run ruff check .
uv run ruff format --check .
uv run codespell src tests docs README.md CHANGELOG.md
uv run deptry src
uv run interrogate -c pyproject.toml src tests         # docstring coverage >= 95%
uv run mypy                                             # strict
uv run ty check
uv run pytest                                           # also checks pyproject == CITATION == README
uv run --group docs sphinx-build -W --keep-going -b html docs docs/_build/html   # docs build, warnings are errors
```

`uv run pytest` also enforces test coverage >= 97% (`fail_under` in
`[tool.coverage.report]`).

Do not weaken the gate to make it pass. Fix the code, or if a rule is genuinely
wrong for a case, add a narrowly-scoped ignore with a comment explaining why.

## Conventions

- **Docstrings**: verbose Google style: a summary line, an explanatory
  paragraph, then typed `Args:` / `Returns:` / `Yields:` / `Raises:`. Every
  public and most private functions are documented; `interrogate` and the ruff
  `D`/`DOC` rules enforce this. Comment non-obvious lines.
- **Typing**: `mypy --strict` and `ty check` must pass; annotate everything.
  `from __future__ import annotations` is on.
- **Exceptions**: assign the message to a `msg` variable, then `raise` (ruff
  `EM`). User-facing messages are fine.
- **HTTP**: every request goes through `Eurostat.dataset_json`, the single choke
  point, via wrapkit's `get_with_retries` (`_RETRY_POLICY`) on a session from
  `build_session()` (User-Agent only, no urllib3 retries, so every attempt
  waits on the throttle). The async client's choke point is
  `AsyncEurostat.dataset_json` (httpx, `aget_with_retries`, a semaphore for
  `max_concurrency`, default 1). Both throttles are built with
  `limit=RATE_LIMIT, key="ec.europa.eu"`, so they share one budget; never add
  a request path that bypasses them. An `ASYNCHRONOUS_RESPONSE` warning is
  polled (`async_poll_interval`, `async_timeout`) and then raises
  `ExtractionPendingError`. Tests stub `session.get` (sync) or use
  `httpx.MockTransport` (async); never hit the network in tests. An autouse
  fixture skips the throttle's sleep.
- **JSON-stat**: `_tidy` unravels the row-major flat index using the strides of
  `size`; keep it covered by tests when touching it.
- **Line length**: formatter targets 88; `E501` allows up to 150.
- **Imports**: fire is imported lazily (inside wrapkit's CLI helpers), and
  pandas and polars lazily inside the DataFrame helpers (they are optional
  extras), on purpose. pandas is installed anyway through wrapkit, but
  `wrapkit.frames` imports it, so import that module inside the helpers too.

## Tests

- Never hit the network. Stub `session.get` with the fake session in
  `tests/test_eurostat_client.py` (`_FakeSession`, `_client`).
- A test that needs the real API must be marked `@pytest.mark.live`; those are
  deselected by default (`uv run pytest -m live` runs them).
- CLI tests drive fire directly: `fire.Fire(cli, command=[...])`.
- Add tests for every new behavior; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- pandas is the optional `pandas` extra (`[project.optional-dependencies]`); it
  is also in the `dev` group so the tests can exercise `to_dataframe()`.
  wrapkit depends on pandas and pyarrow, so both are installed in any case.
- A dependency used only indirectly (not imported) must be added to
  `[tool.deptry.per_rule_ignores] DEP002`.

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`**, the README
     citation line, and **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Releases are GitHub releases only: the package is not on PyPI, so a GitHub
  release does **not** publish anywhere. `.github/workflows/publish.yml` runs
  only by hand (`gh workflow run publish.yml --ref vX.Y.Z`), once a PyPI
  Trusted Publisher and the `pypi` environment exist; run from a tag, it first
  checks that the tag, `pyproject` and `CITATION` versions agree.
