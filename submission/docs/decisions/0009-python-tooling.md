# 0009: Python tooling

**Decision.**
* **pip + venv + pip-tools.** The brief asked for pip environment control. Lock files are fully
  hashed, `pip-sync` makes the environment exact, and `pip-audit` reads the same locks. Poetry
  and uv were deliberately avoided.
* **Click + Rich.** Click is mature, composable (groups), and `sphinx-click` generates the CLI
  reference. Rich gives readable tables. Every command also has `--output json`.
* **ruff** for formatting and linting (pycodestyle, pyflakes, isort, bugbear, bandit rules,
  Google docstrings), plus **mypy --strict** with `boto3-stubs`. This found real bugs during
  development (shadowed variables, wrong TypedDicts).
* **pytest + moto + pytest-cov** with **branch** coverage, gated at 90%. Integration tests are
  marked and run against Floci.
* **Sphinx** (autodoc + napoleon + sphinx-click + MyST + Mermaid, furo theme). Docs live next to
  the code, build with warnings as errors, and the API/CLI pages can't drift from the source.
* **pydantic** only where untrusted input is parsed (manifests). Plain frozen dataclasses
  elsewhere.
