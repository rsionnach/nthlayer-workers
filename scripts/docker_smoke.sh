#!/usr/bin/env bash
# Smoke-test the nthlayer-workers container image [opensrm-7qwi].
#
# Builds the image from this checkout and checks what the Dockerfile promises:
#   1. `serve --help` runs through the ENTRYPOINT and lists serve's flags;
#   2. the installed package is this checkout's version;
#   3. pip finds no broken requirement (nthlayer-common resolved from PyPI);
#   4. the process runs as the non-root uid 10001;
#   5. the data files the code loads at runtime (prompts, safe-action policy,
#      score-store schema) are in the image and load [opensrm-tpxk];
#   6. serve imports every module and starts its runner, and keeps running
#      while core is unreachable (it retries; it does not exit);
#   7. with core still unreachable, `docker stop` ends serve cleanly within
#      its 30s grace, not by SIGKILL (exit 137) [opensrm-c07l].
# Removes its container and image tag on exit. Needs docker and python3
# (3.11+, for tomllib).
set -euo pipefail

cd "$(dirname "$0")/.."
TAG="nthlayer-workers:smoke-$$"
NAME="nthlayer-workers-smoke-$$"

cleanup() {
    docker rm -f "$NAME" >/dev/null 2>&1 || true
    docker image rm "$TAG" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }

# Logs captured before grep: under pipefail, `docker logs | grep -q` can fail
# with SIGPIPE when grep exits on the first match.
runner_started() {
    local logs
    logs=$(docker logs "$NAME" 2>&1)
    grep -q runner_starting <<<"$logs"
}
running() { [ "$(docker inspect -f '{{.State.Running}}' "$NAME")" = "true" ]; }

docker build -q -t "$TAG" . >/dev/null

help=$(docker run --rm "$TAG" --help) || fail "serve --help exited non-zero"
for flag in --core-url --prometheus-url --instance-id; do
    grep -q -- "$flag" <<<"$help" || fail "serve --help does not list $flag"
done
echo "ok: serve --help"

want=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
got=$(docker run --rm --entrypoint nthlayer-workers "$TAG" --version)
[ "$got" = "nthlayer-workers $want" ] || fail "image has '$got', checkout is $want"
echo "ok: version $want"

docker run --rm --entrypoint pip "$TAG" check >/dev/null || fail "pip check found broken requirements"
echo "ok: pip check"

uid=$(docker run --rm --entrypoint id "$TAG" -u)
[ "$uid" = "10001" ] || fail "image runs as uid $uid, not 10001"
echo "ok: runs as uid 10001"

# tests/release-smoke/ (run by release.yml) checks the same in the wheel; this is the image's copy,
# installed from that wheel, read through the same constants the code uses.
docker run --rm --entrypoint python "$TAG" -c '
import tempfile
from pathlib import Path
from nthlayer_common.prompts import load_prompt
from nthlayer_workers.data import PROMPTS_DIR
from nthlayer_workers.measure.store.sqlite import SQLiteScoreStore
from nthlayer_workers.respond.safe_actions.actions import load_safe_action_policy
prompts = sorted(PROMPTS_DIR.glob("*.yaml"))
assert len(prompts) >= 7, prompts
for path in prompts:
    load_prompt(path)
assert load_safe_action_policy(), "no safe actions"
SQLiteScoreStore(Path(tempfile.mkdtemp()) / "scores.db")
' || fail "the image is missing data files the code loads"
echo "ok: prompts, safe-action policy and score-store schema load"

# Port 9 on the container's own loopback: nothing listens, so every core and
# Prometheus call fails fast. The canned LLM keeps respond off the network.
docker run -d --name "$NAME" -e NTHLAYER_LLM_STUB=canned "$TAG" \
    --core-url http://127.0.0.1:9 --prometheus-url http://127.0.0.1:9 >/dev/null
for _ in $(seq 1 60); do
    runner_started && break
    running || { docker logs "$NAME" >&2 2>&1; fail "serve exited before its runner started"; }
    sleep 0.5
done
runner_started || { docker logs "$NAME" >&2 2>&1; fail "serve did not start its runner within 30s"; }
sleep 5
running || { docker logs "$NAME" >&2 2>&1; fail "serve exited while core was unreachable"; }
echo "ok: serve starts and survives an unreachable core"

# docker stop sends SIGTERM and waits -t seconds before SIGKILL, as a pod
# deletion does with terminationGracePeriodSeconds (default 30). serve bounds
# its shutdown at drain_timeout + final_save_timeout (20s) whatever core does.
docker stop -t 30 "$NAME" >/dev/null
code="$(docker inspect -f '{{.State.ExitCode}}' "$NAME")"
[ "$code" = 0 ] || { docker logs "$NAME" >&2 2>&1; fail "docker stop ended serve with exit $code, not 0 (137 = SIGKILL)"; }
echo "ok: SIGTERM stops serve cleanly while core is unreachable"
