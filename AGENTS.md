# Repository Guidelines

## Project Structure & Module Organization
The `ns/` package contains the simulator core, grouped by concern (`collectives`, `demux`, `flow`, `host`, `packet`, `port`, `scheduler`, `shaper`, `switch`, `topos`, `utils`). Mirror that layout when adding primitives so imports stay predictable. Keep runnable scenarios in `examples/` so they double as integration tests (e.g., `uv run python examples/basic.py`). The documentation website is in `docs/`, its pages in `docs/content/docs/`; `docs/README.md` says how to write and preview them. Change the pages together with the code they describe. Treat `build/` as disposable packaging output and keep generated wheels out of commits.

## Build, Test, and Development Commands
Develop on Python 3.15 (see `.python-version`). Keep Python 3.14 support,
excluding 3.14.1 to match NetworkX's requirements. CI runs the checks
below on both versions.
Use `uv sync --locked` to create or update `.venv` and install the project in
editable mode, including pytest, ruff and ty. To refresh dependencies, run
`uv lock --upgrade` followed by `uv sync --locked` and review the lockfile diff.

- `uv run --locked ruff format` formats the code. CI fails if a file is not formatted.
- `uv run --locked ruff check` lints the code. Add `--fix` to apply the safe fixes.
- `uv run --locked ty check` checks the package, scripts, examples and tests.
- `uv run --locked pytest -q` runs regressions. Add new suites under
  `tests/<module>/test_<feature>.py`.
- `uv run --locked python scripts/run_examples.py` runs every file in
  `examples/` and `examples/collectives/` headlessly, with a 90-second timeout per example. It also checks the
  output that a docstring shows below a line `Output:`.
- `uv build` must pass before publishing. Check that the wheel imports and its
  version matches `ns/__init__.py`.

Replay individual scenarios with `MPLBACKEND=Agg uv run --locked python examples/tcp.py`
or `examples/fattree.py`. Real-socket examples require an explicit local setup
and are outside the CI list.

## Coding Style & Naming Conventions
Let `ruff format` lay out the code (100-character lines). People read this code to learn, so separate the logical steps of a method with blank lines and explain in comments why a step is there. Use `snake_case` functions, and `PascalCase` classes (see `ns/flow/cubic.py`). Place new schedulers under `ns/scheduler`, new traffic sources under `ns/packet`, and keep modules single-purpose. Annotate simulator function parameters and returns; reserve `Any` for dynamic composition boundaries such as `out` links and caller-supplied adapters. Each SimPy process should include a short docstring explaining timing assumptions. When editing rate/size math, include a concise comment explaining byte/bit conversions because downstream components rely on those invariants.

## Testing Guidelines
Pytest is the canonical harness; mark stochastic or long-running cases with `@pytest.mark.slow` to keep `uv run pytest -q` fast. Cover control-flow inside SimPy processes by asserting queue order, delay counters, or monitor telemetry, and ensure every new branch yields at least once. Complement unit tests with manual example runs and capture the CLI parameters you used so reviewers can replay them quickly.

## Commit & Pull Request Guidelines
Keep commits short and imperative, mirroring existing history (`Fixed duplicate arrival times...`, `Changed the time...`). Reference issues with `Closes #123` or `(#123)` trailers. Pull requests should describe the topology or algorithm change, list the exact test or example commands used, and link any docs that moved. When behavior changes visibly (e.g., queue occupancy charts), drop screenshots or sink statistics in the description. Keep each PR focused on one theme so reviews stay tractable.
