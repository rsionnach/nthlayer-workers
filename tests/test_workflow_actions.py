"""The actions the workflows run, and what may change them [opensrm-j31lx].

Copied from nthlayer-bench (opensrm-8js76). The lists of actions, jobs and
permissions are this repo's.

A tag or a branch can be moved to other code, and some of these jobs publish to
PyPI or are given the release App's key. So an action from outside GitHub is
pinned to a commit, and the commit is only changed by a merge someone made.

No test here can tell that a commit is the version its comment names: whoever
merges a new pin checks it (`gh api repos/<owner>/<repo>/commits/<tag>`).
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# The version is what a reader checks, and what Dependabot moves with the commit.
PINNED = re.compile(r"[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+")
GITHUBS_OWN = re.compile(r"actions/[\w.-]+@v\d+")


def _workflows() -> dict[str, str]:
    files = [p for p in WORKFLOWS.iterdir() if p.suffix in (".yml", ".yaml")]
    return {path.name: path.read_text(encoding="utf-8") for path in files}


def _uses_lines(text: str) -> list[str]:
    """Each `uses:` value as written, its comment included, which YAML drops."""
    return [
        line.split("uses:", 1)[1].strip()
        for line in text.splitlines()
        if re.match(r"\s*(- )?uses:", line)
    ]


def test_an_action_from_outside_github_is_pinned_to_a_commit():
    for name, text in _workflows().items():
        for uses in _uses_lines(text):
            assert GITHUBS_OWN.fullmatch(uses) or PINNED.fullmatch(uses), (name, uses)


def test_every_action_a_workflow_runs_is_one_of_those_lines():
    """So a `uses` written another way, or a reusable workflow, is not missed."""
    for name, text in _workflows().items():
        jobs = yaml.safe_load(text)["jobs"].values()
        run = [
            part["uses"] for job in jobs for part in (job, *job.get("steps", [])) if "uses" in part
        ]
        assert run == [uses.split(" #")[0] for uses in _uses_lines(text)], name


def test_each_action_is_pinned_to_one_commit_everywhere():
    pins: dict[str, set[str]] = {}
    for text in _workflows().values():
        for uses in _uses_lines(text):
            pins.setdefault(uses.partition("@")[0], set()).add(uses.partition("@")[2])
    assert {
        "astral-sh/setup-uv",
        "googleapis/release-please-action",
        "pypa/gh-action-pypi-publish",
    } <= pins.keys()
    assert {action: refs for action, refs in pins.items() if len(refs) > 1} == {}


def _commands(text: str) -> list[str]:
    """Each step's `run` on one line: a backslash at a line's end joins it to
    the next, as in the shell, and other line breaks become spaces."""
    return [
        re.sub(r"\s+", " ", step["run"].replace("\\\n", ""))
        for job in yaml.safe_load(text)["jobs"].values()
        for step in job.get("steps", [])
        if "run" in step
    ]


def test_no_workflow_merges_a_pull_request():
    """An update that merges unread moves a pin as a tag would move.

    This knows the plain ways to write a merge, and reads comments too: word
    one differently if it trips this. A new job or step is caught by
    the list of privileged jobs below, however it merges. What it cannot see is
    a step already on that list whose script merges in some other way, say
    through a variable or a file it calls: that is left to review."""
    merges = re.compile(
        r"\bgh\b.*\bpr\b.*\bmerge\b|pulls/\S+/merge|pulls\.merge"
        r"|auto-?merge|mergePullRequest",
        re.IGNORECASE,
    )
    for name, text in _workflows().items():
        found = [
            match.group() for part in (text, *_commands(text)) if (match := merges.search(part))
        ]
        assert found == [], name


def _is_privileged(workflow: dict, job: dict) -> bool:
    """It may write to the repo, ask for the identity PyPI trusts, or read a
    secret. In doubt it is: with no `permissions` a repo setting decides, and
    any mention of secrets counts, since GitHub reads the name in any case and
    anywhere in an expression."""
    permissions = job.get("permissions", workflow.get("permissions"))
    granted = permissions.values() if isinstance(permissions, dict) else [permissions]
    return (
        any(level not in ("read", "read-all", "none") for level in granted)
        or "secrets" in f"{job} {workflow.get('env')}".lower()
    )


def _privileged_jobs() -> dict[tuple[str, str], dict]:
    """(file, job id) to job."""
    workflows = {name: yaml.safe_load(text) for name, text in _workflows().items()}
    return {
        (name, job_id): job
        for name, workflow in workflows.items()
        for job_id, job in workflow["jobs"].items()
        if _is_privileged(workflow, job)
    }


def test_the_privileged_jobs_and_their_steps_are_these():
    """A new job, or a new step in one of these, is added here on purpose: it
    could merge, publish, or restore a cache that other jobs write."""
    steps = {
        key: [
            step["uses"].partition("@")[0] if "uses" in step else step["name"]
            for step in job.get("steps", [])
        ]
        for key, job in _privileged_jobs().items()
    }
    assert steps == {
        ("release-please.yml", "release-please"): [
            "actions/create-github-app-token",
            "googleapis/release-please-action",
            "Release summary",
        ],
        ("release.yml", "publish"): [
            "actions/checkout",
            "astral-sh/setup-uv",
            "Set up Python",
            "Build package",
            "Verify package",
            "Smoke test in clean Docker container",
            "pypa/gh-action-pypi-publish",
        ],
        ("lock-refresh.yml", "refresh"): [
            "actions/checkout",
            "Read the nthlayer-common floor",
            "actions/checkout",
            "astral-sh/setup-uv",
            "Upgrade the lock",
            "actions/create-github-app-token",
            "Propose it",
        ],
    }


def test_the_privileged_jobs_run_on_githubs_own_machines():
    """A fresh one each time: a machine of ours would keep what a job left on it."""
    assert {job["runs-on"] for job in _privileged_jobs().values()} == {"ubuntu-latest"}


def test_what_starts_a_privileged_job_is_this():
    """Started by anything else, it could publish, or be given a secret, for code
    nobody merged. PyYAML reads the key `on` as True."""
    workflows = {name: yaml.safe_load(text) for name, text in _workflows().items()}
    assert {name: workflows[name][True] for name, _ in _privileged_jobs()} == {
        "release-please.yml": {"push": {"branches": ["main"]}},
        "release.yml": {"release": {"types": ["published"]}, "workflow_dispatch": None},
        "lock-refresh.yml": {"schedule": [{"cron": "23 5 * * 1"}], "workflow_dispatch": None},
    }


def test_the_privileged_jobs_set_nothing_else():
    """A `container` or `services` image can be moved as a tag can, and the job
    runs in it. So a new setting of any kind is allowed here on purpose."""
    keys = {key for job in _privileged_jobs().values() for key in job}
    assert keys == {"permissions", "runs-on", "steps", "timeout-minutes"}


def test_the_privileged_jobs_are_granted_no_more_than_this():
    """What GITHUB_TOKEN may do in each, from the job or else its workflow."""
    workflows = {name: yaml.safe_load(text) for name, text in _workflows().items()}
    granted = {
        (name, job_id): job.get("permissions", workflows[name].get("permissions"))
        for (name, job_id), job in _privileged_jobs().items()
    }
    pull_requests = {"contents": "write", "pull-requests": "write"}
    assert granted == {
        ("release-please.yml", "release-please"): pull_requests,
        ("release.yml", "publish"): {"id-token": "write"},
        ("lock-refresh.yml", "refresh"): {"contents": "read"},
    }


def test_the_privileged_jobs_keep_no_cache():
    """setup-uv caches by default on GitHub's runners, and other jobs write it.
    setup-python does when asked; a step that is all cache is a new step above."""
    asked = [
        (*key, step["uses"].partition("@")[0], name, value)
        for key, job in _privileged_jobs().items()
        for step in job.get("steps", [])
        if "uses" in step
        for name, value in step.get("with", {}).items()
        if "cache" in name
    ]
    assert sorted(asked) == [
        ("lock-refresh.yml", "refresh", "astral-sh/setup-uv", "enable-cache", False),
        ("release.yml", "publish", "astral-sh/setup-uv", "enable-cache", False),
    ]
