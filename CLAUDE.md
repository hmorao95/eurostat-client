# CLAUDE.md

This project's agent instructions live in [AGENTS.md](AGENTS.md). Read and follow
them.

@AGENTS.md

Key reminders for this repo:

- Run the full quality gate before committing (see AGENTS.md): ruff,
  ruff-format, codespell, deptry, interrogate, mypy, ty, pytest (which also
  checks the version in pyproject, CITATION and the README).
- Branch, open a PR, squash-merge when CI is green.
- Commit as the repository owner; never add a Co-Authored-By or AI-authorship
  trailer to commits, tags or PRs.
- The Eurostat API needs no key. Never commit secrets; if a credential is ever
  needed, read it from an environment variable.
- The import name is `eurostat_client`, not `eurostat` (that is a different
  package on PyPI).
- Releases bump the version in `pyproject.toml`, `CITATION.cff`, the README
  citation and `uv.lock` together; releases are GitHub-only (not on
  PyPI; `publish.yml` is run by hand).
