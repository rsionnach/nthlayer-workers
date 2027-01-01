"""Propose the upgraded uv.lock as a pull request [opensrm-qr1w].

``.github/workflows/lock-refresh.yml`` runs this each week, after
``uv lock --upgrade``. Dependabot cannot do it: it reads only this repo's
files, and nthlayer-common is a path source outside them. Decision:
nthlayer/docs/superpowers/decisions/consumer-lock-refresh.md.

Usage: ``python3 scripts/propose_lock.py``, in a full clone (``fetch-depth: 0``)
of a clean ``main`` where only uv.lock was changed, with ``git`` and ``gh`` able
to push and open pull requests. It keeps ONE branch, ``lock-refresh``, and one
pull request, and replaces what it proposed before. It never merges.

Exit 0: proposed, or uv.lock already holds the newest versions. Exit 1, with the
reason on stderr, and nothing pushed: another file changed as well; the branch
holds work that is not this script's (someone is fixing what the upgrade broke:
merge or close the pull request); or the open pull request has nothing left to
propose. A ``git`` or ``gh`` that fails also ends it with 1; the next run picks
up where it stopped.

Standard library only: CI runs it on the runner's own python3.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tomllib

BRANCH = "lock-refresh"
LOCK = "uv.lock"
SUBJECT = "chore(deps): refresh uv.lock"  # chore: no release, the wheel has no lock
TITLE = "Refresh the locked dependencies"
AUTHOR = "github-actions[bot]"
EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class RefusedError(RuntimeError):
    """The lock cannot be proposed as things stand."""


def _run(*command: str) -> str:
    """The command's output. Its own stderr goes to the job's log."""
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def versions(lock: str) -> dict[str, str]:
    """Each package's version, or versions where the lock holds several."""
    found: dict[str, set[str]] = {}
    for package in tomllib.loads(lock).get("package", []):
        # A path source has no version when its project computes one.
        found.setdefault(package["name"], set()).add(package.get("version", "?"))
    return {name: ", ".join(sorted(held)) for name, held in found.items()}


def _release_lines(held: str) -> set[tuple[str, ...]]:
    """What a compatible release keeps of each version: X of X.Y.Z, 0.X of 0.X.Y."""
    numbers = [version.split(".") for version in held.split(", ")]
    return {tuple(number[:2] if number[0] == "0" else number[:1]) for number in numbers}


def describe(old: dict[str, str], new: dict[str, str]) -> str:
    """The pull request's text: what changed, the likeliest to break first."""
    changed = [name for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]
    breaking = [name for name in changed
                if _release_lines(old[name]) != _release_lines(new[name])]
    sections = {
        "May break (a new major, or a new 0.x)": [
            f"{name} {old[name]} -> {new[name]}" for name in breaking],
        "Other updates": [
            f"{name} {old[name]} -> {new[name]}" for name in changed if name not in breaking],
        "Added": [f"{name} {new[name]}" for name in sorted(new.keys() - old.keys())],
        "Removed": [f"{name} {old[name]}" for name in sorted(old.keys() - new.keys())],
    }
    text = [
        "The newest versions the declared ranges allow, from `uv lock --upgrade`. Only"
        f" `{LOCK}` changes, so users are not affected: they already get these versions."
        " CI on this pull request shows whether the suite passes on them.",
        "If it does not, push the fix to this branch. The weekly job then leaves the"
        " branch alone for as long as this pull request is open.",
    ]
    for heading, lines in sections.items():
        if lines:
            text.append(f"**{heading}**\n" + "\n".join(f"- {line}" for line in lines))
    if not any(sections.values()):
        text.append("No version changed, only how the lock is written.")
    return "\n\n".join(text) + "\n"


def _branch_head() -> str:
    """The commit the branch is at on the remote, "" when there is no branch."""
    listed = _run("git", "ls-remote", "origin", f"refs/heads/{BRANCH}")
    return listed.split()[0] if listed else ""


def _open_pull_request() -> str:
    """The number of this repo's own open pull request, "" when there is none."""
    listed = json.loads(_run("gh", "pr", "list", "--head", BRANCH, "--base", "main",
                             "--state", "open", "--json", "number,isCrossRepository"))
    # gh matches the branch's name only, and a fork may have one of that name.
    return next((str(row["number"]) for row in listed if not row["isCrossRepository"]), "")


def _refuse_others_work(head: str, pull_request: str) -> None:
    """Refuse to replace a branch that holds what someone else added.

    With no pull request open, its commit may be the one a merged or closed pull
    request ended at. GitHub keeps that, so replacing the branch loses nothing.
    """
    if not pull_request and head in _run("git", "ls-remote", "origin", "refs/pull/*/head"):
        return
    _run("git", "fetch", "--quiet", "origin", head)
    # The committer, not the author: amending the job's commit keeps its author.
    log = _run("git", "log", "--no-merges", "--format=%h %ce", f"HEAD..{head}")
    others = [line for line in log.splitlines() if line.split()[1] != EMAIL]
    # A merge is only GitHub's "Update branch", unless it holds something that
    # merging alone does not give.
    others += _run("git", "log", "--merges", "--remerge-diff", "--name-only", "--format=",
                   f"HEAD..{head}").split()
    if others:
        raise RefusedError(
            f"{BRANCH} holds work that is not this job's (a rebase counts as such):"
            f" {'; '.join(others)}. Merge or close its pull request, or delete the branch"
            " if it has none")


def propose() -> str:
    """Push the branch and open or update its pull request; say what was done."""
    changed = _run("git", "status", "--porcelain").splitlines()
    pull_request = _open_pull_request()
    if not changed:
        if pull_request:
            raise RefusedError(
                f"main already holds the newest versions: close pull request {pull_request}")
        return f"{LOCK} already holds the newest versions"
    if changed != [f" M {LOCK}"]:
        raise RefusedError(f"more than {LOCK} changed: {'; '.join(changed)}")
    head = _branch_head()
    if head:
        _refuse_others_work(head, pull_request)
    with open(LOCK, encoding="utf-8") as lock:
        body = describe(versions(_run("git", "show", f"HEAD:{LOCK}")), versions(lock.read()))
    _run("git", "-c", f"user.name={AUTHOR}", "-c", f"user.email={EMAIL}",
         "commit", "--quiet", "-m", SUBJECT, "--", LOCK)
    # Not again when an open one says the same: a push runs CI and drops reviews.
    if not pull_request or _run("git", "diff", "--name-only", head, "HEAD"):
        # The lease: refused if someone pushed since the look above. An empty one
        # means the branch must not exist.
        _run("git", "push", "--quiet", f"--force-with-lease=refs/heads/{BRANCH}:{head}",
             "origin", f"HEAD:refs/heads/{BRANCH}")
    if pull_request:
        _run("gh", "pr", "edit", pull_request, "--body", body)
        return f"updated pull request {pull_request}"
    return "opened " + _run("gh", "pr", "create", "--head", BRANCH, "--base", "main",
                            "--title", TITLE, "--body", body).strip()


def main() -> int:
    try:
        print(propose())
    except RefusedError as exc:
        print(f"propose_lock: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        # Not the whole command: gh's holds the pull request's text. Its own
        # message is in the log above.
        print(f"propose_lock: {' '.join(exc.cmd[:3])} ended with {exc.returncode}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
