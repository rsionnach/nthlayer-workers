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
uv run pytest -q                       # full suite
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
  [--max-expiries-per-cycle 100] \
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
  4. Install uv via `astral-sh/setup-uv`.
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

- `googleapis/release-please-action`. Push to `main` inspects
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
- The release is made with the release App's token, not `GITHUB_TOKEN`,
  whose events start no workflow; that is why `release.yml` runs by itself.
- **Python dependencies:** `.github/workflows/lock-refresh.yml` upgrades
  `uv.lock` each Monday, with nthlayer-common at the floor tag, and keeps
  one pull request, "Refresh the locked dependencies", on the branch
  `lock-refresh`. Majors come along, so nothing merges it by itself: read
  what it upgrades, then merge it on green CI with `--match-head-commit`.
  If CI is red on it, push the fix to that branch; the pull request then
  needs an R5 gate (`docs/r5-gate.md` in the nthlayer repo), and the job
  fails rather than overwrite it for as long as it is open. It never moves
  the nthlayer-common floor (CLAUDE.md, "A declared dependency range must
  admit exactly the versions tested"). `scripts/propose_lock.py` is
  nthlayer-bench's, byte for byte, as in every consumer that has it: change
  them all [opensrm-5bnjc].
- **GitHub Actions:** an action from outside GitHub is pinned to a commit,
  with its version in a comment; GitHub's own `actions/*` stay on a major
  tag. Dependabot (`.github/dependabot.yml`) proposes updates on Mondays,
  and nothing merges them by itself. Before merging one, read the action's
  changes and check that its new commit is what the version's tag names
  (`gh api repos/<owner>/<repo>/commits/<tag> --jq .sha`): no test can.
  `tests/test_workflow_actions.py` holds the rest, and lists the steps and
  permissions of each job that can write or is given a secret: a new one is
  added there [opensrm-j31lx]. `dependabot.yml` has no Python entry: Dependabot cannot
  read a path source outside this repo.
