# Agent guide

Instructions for AI coding agents working in this repository. Human contributors
may find it useful too.

## What this is

`eurostat-client` is a small, typed, generic Python client for the Eurostat
dissemination API (EU open statistics). For any dataset code it fetches the
JSON-stat response and unpacks the flattened value array into tidy
per-observation rows, decoding every dimension to code and label and attaching
status flags. It also lists a dataset's dimensions, returns an optional pandas
DataFrame, and has a python-fire CLI.

Layout:

- `src/eurostat_client/`: the package.
  - `__init__.py` re-exports the public names and defines `__version__`;
    `__main__.py` enables `python -m eurostat_client`; `py.typed`.
  - `cli.py`: the python-fire CLI (`_Cli`, `main()`) and `cli()`, the
    console-script target.
  - `client.py`: `Eurostat`, `AsyncEurostat`, `build_session`, `BASE`,
    `COMEXT_BASE` and `RATE_LIMIT`; the only module that makes HTTP requests.
  - `exceptions.py`: `ExtractionPendingError` and `MissingCodesWarning`.
  - `jsonstat.py`: unpacks JSON-stat payloads into rows and the wide, tidy
    and polars frames.
  - `incremental.py`: the `update_csv` / `new_observations` helpers.
  - `missing_codes.py`: finds requested codes without observations.
- `tests/`: network-mocked pytest suite (no API calls by default): one
  `test_<module>.py` per module, the fake sessions and synthetic payloads in
  `fakes.py`, shared fixtures in `conftest.py`, live tests in `test_live.py`.

Shared plumbing comes from [`wrapkit`](https://github.com/hmorao95/wrapkit),
pinned by git tag in `pyproject.toml`: the package logger, CLI logging
(`_configure_logging` still validates the level itself, so a numeric
`--log-level` gets the same message), the `main()` runner, polars conversion,
Parquet writing, and the HTTP layer: `Eurostat` and `AsyncEurostat` derive
from `wrapkit.client.BaseClient` and `AsyncBaseClient`, which own the session
(or httpx client), the User-Agent, the timeout, the throttle and the retries.
Fix shared bugs there, release a tag,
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

`.python-version` pins the local environment to Python 3.12, the supported
floor. CI sets `UV_PYTHON` to the same version for the job.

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

`uvx pre-commit run --all-files` runs the hooks in `.pre-commit-config.yaml`
(install them once with `uvx pre-commit install`). Besides ruff, codespell,
mypy and ty they validate `pyproject.toml` (validate-pyproject), check that
`uv.lock` matches it (uv-lock) and lint the workflows (zizmor, actionlint,
check-github-workflows). mypy and ty run through `uv run` at the locked
versions; every other hook is pinned to a commit SHA. Update them with
`uvx pre-commit autoupdate --freeze`, then set ruff and codespell back to the
versions in `uv.lock` if it moved them past those.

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
  point, which calls wrapkit's `BaseClient._send` (retries from
  `_RETRY_POLICY`; the session has no urllib3 retries, so every attempt waits
  on the throttle). The async client's choke point is
  `AsyncEurostat.dataset_json` (`AsyncBaseClient._send` over httpx, a
  semaphore for `max_concurrency`, default 1). The settings both share are
  class attributes of `_EurostatBase` (`rate_limit = RATE_LIMIT`,
  `throttle_key = "ec.europa.eu"`, so one budget; `response_encoding = None`;
  `force_user_agent = False`, so a caller's session keeps its own
  User-Agent), and its hooks keep the client's behaviour: `_announce` logs
  `GET <dataset> <query dict>`, `_check` accepts every answer so that
  `dataset_json` polls a pending extraction before `raise_for_status`, and
  `_repr_fields` names `base`, `lang` and `timeout`. `base` and `throttle`
  are properties over wrapkit's `base_url` and throttle. Each `__init__` sets
  `user_agent` (`_USER_AGENT`, or the async `user_agent` argument). Never add
  a request path that bypasses `_send`. An `ASYNCHRONOUS_RESPONSE` warning is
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
  `tests/fakes.py` (`FakeSession`, `make_client`); CLI tests that build their
  own client use `serve_cli`. `conftest.py` loads `wrapkit.testing` for a
  fresh throttle history (`wrapkit_fresh_throttles`).
- A test that needs the real API must be marked `@pytest.mark.live`; those are
  deselected by default (`uv run pytest -m live` runs them).
- CLI tests drive fire directly: `fire.Fire(es_cli._Cli, command=[...])`.
- Add tests for every new behavior; keep coverage healthy.

## Dependencies

- Add runtime deps with `uv add <pkg>`; dev/typing deps go in the `dev`/`typing`
  groups in `pyproject.toml`.
- pandas is the optional `pandas` extra (`[project.optional-dependencies]`); it
  is also in the `dev` group so the tests can exercise `to_dataframe()`.
  wrapkit depends on pandas and pyarrow, so both are installed in any case.
- A dependency used only indirectly (not imported) must be added to
  `[tool.deptry.per_rule_ignores] DEP002`.

## Citation and data terms

Keep `CITATION.cff` and the README citation in step with each release (the
author e-mail is the GitHub no-reply address), and keep the README "Data and
terms" section true: the MIT License covers the code only, Eurostat's copyright
notice, credit line and non-commercial exceptions are stated, and nothing that
Eurostat's terms forbid redistributing is committed or shipped in the package.

## Writing for human readers

- Code comments, docstrings, docs, changelog entries, commit messages and PR
  descriptions are read later by someone who was not in the session that
  produced them. Write them for that reader.
- Describe the final code and facts you checked. Lead with the behaviour a
  user sees, or the problem being fixed, before the implementation, and spell
  functions, files and parameters exactly as the code does.
- Leave out abandoned approaches, intermediate edits, the tools and local
  commands used, branch or draft status and the session's history, unless the
  reader needs them.
- A PR description says what changed and why. It does not repeat the checks CI
  runs; it does mention what CI cannot show, such as a run against the live
  API or a decision about the source's data terms.
- Keep useful existing comments; change them only when the change makes them
  wrong.
- Before finishing, reread every text you changed as a reader with none of the
  session's context.

## Code review

- Review thoroughly: report bugs, regressions, missing or weak tests, unclear
  code, needless complexity and departures from this guide.
- Number the findings, order them from most to least severe, give the file and
  line of each and say whether it blocks the merge.
- Review the change itself: leave pre-existing problems in untouched code out
  of it, and do not hold human authors to rules meant only for agents (such as
  committing as the repo owner).

## Git and releases

- Work on a branch (`feature/…`, `fix/…`, `chore/…`), open a PR, and squash-merge
  once CI is green. Reference issues with `Closes #N`.
- **Commit as the repo owner.** Do not skip hooks or bypass signing.
- **Releasing** (SemVer): after merging to `main`,
  1. move the `[Unreleased]` changelog items under a new `## [X.Y.Z] - <date>`
     section and update the compare links at the bottom;
  2. bump the version in **`pyproject.toml`**, **`CITATION.cff`**, the README
     citation line, `__version__` in **`src/eurostat_client/__init__.py`**,
     and **`uv.lock`** (`uv lock`);
  3. commit, push, wait for CI;
  4. `git tag -a vX.Y.Z` and `gh release create vX.Y.Z`.
- Publishing: a published GitHub release runs
  `.github/workflows/publish.yml` (`uv build` + `uv publish` via PyPI Trusted
  Publishing, no token), after checking that the tag, `pyproject.toml`,
  `CITATION.cff` and `__version__` versions agree. It can also be run by hand. The PyPI
  distribution is `eurostat-client`; wrapkit comes from PyPI. A Trusted Publisher and the
  `pypi` environment must exist before the first release.
