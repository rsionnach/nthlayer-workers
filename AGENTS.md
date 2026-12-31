# nthlayer-workers — agent-facing commands

Unified Tier 2 background computation. Houses all worker modules:
observe, measure, correlate, respond, learn. Talks to nthlayer-core
exclusively via HTTP — never touches the SQLite store directly.

## Stack

- Python ≥3.11, `uv`-managed.
- Tests: `pytest`, `pytest-asyncio` (`asyncio_mode = "auto"`),
  `respx>=0.21` (HTTP mocking).
- Lint: `ruff`. **Floor frozen** at
  `select = ["E4", "E7", "E9", "F", "I", "UP", "SIM", "B"]`
  post-opensrm-po23; `E501` and the full `W` family are separate
  hygiene calls, not part of the floor.
- Typecheck: **not configured** (no `mypy.ini`, no `pyrightconfig.json`,
  no `[tool.mypy]`/`[tool.pyright]` in `pyproject.toml`). TODO: wire
  one when the rest of the ecosystem standardises.

## Build / test / lint / run commands

```bash
uv sync --extra dev                    # set up .venv
uv pip install -e .                    # editable install (one-shot)
uv run pytest -q                       # full suite (1873 passed, 1 skipped)
uv run pytest tests/test_<name>.py -v  # single file
uv run pytest -k "<expr>" -v           # single test by name
uv run ruff check src/ tests/          # lint
docker build -t nthlayer-workers .     # container image (Dockerfile)
scripts/docker_smoke.sh                # build the image and smoke-test it (see its header)

# Run the worker modules (or some: --modules respond,learn). A second process
# stands by: each module runs where its lease in core is held
nthlayer-workers serve \
  --core-url http://localhost:8000 \
  --instance-id worker-0 \
  --prometheus-url http://localhost:9090 \
  [--modules NAME[,NAME...]] \
  [--collect-interval 60] [--drift-interval 1800] \
  [--topology-interval 86400] [--correlate-interval 10] \
  [--change-lookback-seconds 1800] [--change-skew-seconds 60] \
  [--topology-drift-interval 3600] [--contract-interval 3600] \
  [--measure-interval 60] [--respond-interval 30] \
  [--outcome-interval 60] [--retrospective-interval 30] \
  [--expiry-threshold-days 7] [--min-resolution-age-hours 1] \
  [--retrospective-quiet-minutes 10] [--retrospective-max-age-hours 24] \
  [--tempo-endpoint http://tempo:3200]

# CLI-only deploy gate (no HTTP API in v1.5)
nthlayer-workers gate \
  --service <svc> [--tier critical] [--commit-sha <sha>] \
  --core-url http://localhost:8000 [--max-evidence-age 180] [--allow-missing-evidence]
# Exit codes: 0=APPROVED/WARNING, 1=could not evaluate, 2=BLOCKED.

# How verdicts and incidents turned out, read from core:
nthlayer-learn accuracy --producer <system> --core-url http://localhost:8000
nthlayer-learn retrospective --incident-verdict <id> --core-url http://localhost:8000
nthlayer-learn recommendations --incident <id>

# The older per-module commands have no console script:
python -m nthlayer_workers.observe --help
python -m nthlayer_workers.measure --help
python -m nthlayer_workers.correlate.cli --help
python -m nthlayer_workers.respond --help
```

Ecosystem testing conventions: [../nthlayer/docs/testing.md](../nthlayer/docs/testing.md).

## CI

- `.github/workflows/ci.yml` triggers on push/PR to `main`. Two jobs:
  `test` (matrix Python 3.11 / 3.12 / 3.13, `fail-fast: false`, full
  signal across all versions on failure) and `lint` (3.12).
- Steps, per job:
  1. Checkout `nthlayer-workers`.
  2. Read the nthlayer-common floor:
     `scripts/common_floor_tag.py pyproject.toml` prints `v<floor>`
     (core's script, copied byte for byte and checked by the front
     door's canary-watch; tests in `tests/test_common_floor_tag.py`).
  3. Checkout `nthlayer-common` at that tag as a sibling
     (`path: nthlayer-common`), because `pyproject.toml` declares
     `nthlayer-common = { path = "../nthlayer-common", editable =
     true }` and the relative path must resolve the same way locally
     and in CI. A common release therefore changes nothing here until
     the floor is raised [opensrm-nzs2.3]. `test` also checks out
     `opensrm` for the spec examples.
  4. Install uv via `astral-sh/setup-uv@v7`.
  5. `uv sync --extra dev --python <version>`.
  6. `test`: `uv run ruff check src/ tests/` then `uv run pytest -q`;
     `lint`: `uv run ruff check src/ tests/`. Ruff runs in `test` as well
     because the main ruleset requires only the `test (3.x)` checks.
- `.github/workflows/common-main-canary.yml` runs the suite against
  nthlayer-common's `main` nightly and on `workflow_dispatch`, never on
  a pull request, deselecting only the floor-equality guard. A red run
  means file a bead or raise the floor. Not a required check.
- First-run baseline: green, ~44s.

## Release

- `googleapis/release-please-action@v4`. Push to `main` inspects
  Conventional Commits and maintains a release PR. Config:
  `release-please-config.json` + `.release-please-manifest.json`.
- Conventional Commit taxonomy: `feat`/`fix`/`perf`/`deps`/`refactor`/
  `docs` surface in the changelog; `chore`/`test`/`ci`/`build`/`style`
  are hidden.
- Release PR merge → release-please cuts the tag → `release.yml` runs
  trusted-publishing PyPI flow.
- **Docker smoke gate** between `twine check` and PyPI publish: a
  `python:3.11-slim` container mounts `dist/` and
  `tests/release-smoke/` read-only, installs the freshly-built wheel +
  pytest + packaging, runs the smoke suite. Failure blocks publish. The suite's
  `test_resolved_dependencies.py` checks which `nthlayer-common` major
  PyPI resolved against `EXPECTED_MAJORS`; a deliberate major upgrade
  must change that constant.
- **Known trigger issue** (`opensrm-pdoe`): `release.yml` fires on
  `release: published`. The `GITHUB_TOKEN`-cascade-block means
  release-please-created releases do not trigger `release.yml`
  automatically. Remediation: pivot to `push: tags: ['v*']` or
  configure release-please with a PAT.
- Dependabot: two ecosystems (`uv` + `github-actions`) on
  Monday-morning Europe/Dublin schedule. Sibling `nthlayer-*` packages
  and dev deps grouped into weekly PRs. Auto-merge policy in
  `.github/workflows/dependabot-automerge.yml`: external runtime patch
  and dev patch/minor auto-merge; sibling packages and any major bump
  require review.
