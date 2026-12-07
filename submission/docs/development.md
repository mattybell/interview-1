# Development

## Environment (pip only)

Dependencies are managed with plain `venv` + **pip-tools**:

| File | Role |
|---|---|
| `pyproject.toml` | Runtime dependency *ranges* (the input for `base.txt`) |
| `requirements/base.txt` | Compiled, **hashed** runtime pins |
| `requirements/dev.in` | Dev tooling, constrained by `base.txt` |
| `requirements/dev.txt` | Compiled, **hashed** dev pins |

```bash
make venv      # python3.12 -m venv .venv + pip-tools
make install   # pip-sync both lock files (exact match), then editable install of fleetctl
make lock      # re-resolve after changing pyproject.toml or dev.in
```

`pip-sync` makes the virtualenv match the lock files *exactly*: extra packages are removed. Every
download is hash-checked.

## Quality gates

```bash
make check     # = lint + typecheck + security + test + docs
```

| Target | Tools |
|---|---|
| `make lint` | `ruff format --check`, `ruff check` (incl. docstrings, bandit rules), `terraform fmt -check`, `terraform validate` |
| `make typecheck` | `mypy --strict` with `boto3-stubs` |
| `make security` | `bandit`, `pip-audit --require-hashes`, `checkov` (container `bridgecrew/checkov:3.4.5`) |
| `make test` | `pytest` + `pytest-cov`, **branch** coverage, fails under **90%** |
| `make test-integration` | Real Floci end-to-end (`-m integration`) |
| `make docs` | Sphinx with `-W` (any warning fails the build) |
| `make cov-html` | HTML coverage report in `htmlcov/` |

`pre-commit install` wires ruff, mypy, bandit and terraform fmt into `git commit`. The hooks run
the tool versions pinned in `requirements/dev.txt`.

## Tests

* `tests/unit/` (~125 tests, under a minute, no network). AWS comes from **moto**. Devices are a
  `FakeDevices` executor that parses the *rendered* deploy script header, so the rendering and
  quoting path is exercised for real.
* `tests/integration/` (5 tests, ~35 s). These run the real `deploy.sh` in real Floci instance
  containers over real SSM. They use `cluster-b` and restore it afterwards. The suite skips
  itself when Floci isn't running.

## Documentation

This site is built by Sphinx from `docs/` (Markdown via MyST). The **CLI reference** is generated
from Click (`sphinx-click`). The **API reference** is generated from docstrings (`autodoc` +
`napoleon`, Google style, enforced by ruff's `D` rules). Diagrams are Mermaid.

```bash
make docs && open docs/_build/html/index.html
```
