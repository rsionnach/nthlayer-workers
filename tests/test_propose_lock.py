"""The weekly lock refresh: scripts/propose_lock.py and its workflow [opensrm-5bnjc].

Copied from nthlayer-core (opensrm-fmyz4), which has it from nthlayer-bench
(opensrm-qr1w). What it says of the workflows and the lint rules is this repo's.

The script runs as CI runs it, in a clone of a real (local) remote. Only ``gh``
is a stand-in: it records its arguments and answers ``pr list``. The locks are
cut down from uv's own; ``test_it_reads_the_lock_uv_writes`` holds the script to
the real one.
"""
from __future__ import annotations

import importlib.util
import itertools
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "propose_lock.py"
WORKFLOWS = ROOT / ".github" / "workflows"

GH = """#!{python}
import json, sys
with open({calls!r}, "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["pr", "list"]:
    print({listed!r})
if sys.argv[1:3] == ["pr", "create"]:
    if {create_fails!r}:
        sys.exit("HTTP 502")
    print("https://github.com/o/r/pull/7")
"""


def _load():
    spec = importlib.util.spec_from_file_location("propose_lock", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


proposer = _load()


def lock(**packages: str) -> str:
    return "version = 1\n" + "".join(
        f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        for name, version in packages.items())


class Repo:
    """A clone of a remote whose main holds a lock, and a stand-in for gh."""

    def __init__(self, tmp_path: Path) -> None:
        self.remote, self.clone = tmp_path / "remote.git", tmp_path / "clone"
        self.calls, self.bin = tmp_path / "calls", tmp_path / "bin"
        self.runs, self.new = tmp_path / "runs", {}
        self.runs.mkdir()
        self.bin.mkdir()
        self.pull_requests()
        self.env = {**os.environ, "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}"}
        self.clone.mkdir()
        self.git("init", "-q", "--bare", "-b", "main", str(self.remote))
        self.git("clone", "-q", str(self.remote), ".")
        self.git("checkout", "-q", "-B", "main")
        self.commit(lock(textual="8.2.4", rich="14.3.4"), "one@example.com")
        self.git("push", "-q", "origin", "main")

    def pull_requests(self, *numbers: int, forks: tuple[int, ...] = (),
                      create_fails: bool = False) -> None:
        """The open ones for the branch's name, as `gh pr list --json` prints them."""
        listed = json.dumps([{"isCrossRepository": number in forks, "number": number}
                             for number in sorted((*forks, *numbers))])
        gh = self.bin / "gh"
        gh.write_text(GH.format(python=sys.executable, calls=str(self.calls), listed=listed,
                                create_fails=create_fails))
        gh.chmod(0o755)

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.clone, env=self.env, check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, text: str, email: str, name: str = "uv.lock") -> None:
        (self.clone / name).write_text(text)
        self.git("add", name)
        self.git("-c", "user.name=x", "-c", f"user.email={email}", "commit", "-qm", "x")

    def upgrade(self, **packages: str) -> None:
        """What `uv lock --upgrade` leaves changed in the next run's checkout."""
        self.new = {"uv.lock": lock(**packages)}

    def checkout(self) -> Path:
        """A fresh one of main, as each weekly run has, with nothing of the branch."""
        run = self.runs / str(len(list(self.runs.iterdir())))
        # --no-local: a plain local clone also copies what only the branch has.
        self.git("clone", "-q", "--no-local", "--single-branch", "-b", "main",
                 str(self.remote), str(run))
        for name, text in self.new.items():
            (run / name).write_text(text)
        self.new = {}
        return run

    def propose(self) -> subprocess.CompletedProcess:
        self.calls.unlink(missing_ok=True)
        return subprocess.run([sys.executable, SCRIPT], cwd=self.checkout(), env=self.env,
                              capture_output=True, text=True, check=False)

    def asked(self) -> list[list[str]]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def branch(self) -> str:
        """The proposed branch's commit on the remote, "" when there is none."""
        return self.git("ls-remote", "origin", "refs/heads/lock-refresh").partition("\t")[0]


@pytest.fixture(autouse=True)
def no_git_settings_of_the_callers(monkeypatch):
    """Git sets GIT_DIR for a hook and for `rebase --exec` in a linked worktree.
    With it, the git calls below changed and pushed the caller's own repo."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


@pytest.fixture
def repo(tmp_path) -> Repo:
    return Repo(tmp_path)


def test_these_tests_stay_out_of_the_callers_repo(tmp_path):
    """Run one as a git hook would: with git's variables naming the caller's repo."""
    theirs = tmp_path / "theirs"
    subprocess.run(["git", "init", "-q", theirs], check=True)
    before = {path: path.read_bytes() for path in theirs.rglob("*") if path.is_file()}
    assert theirs / ".git" / "config" in before
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", f"--basetemp={tmp_path / 'ours'}",
         f"{__file__}::test_an_upgraded_lock_becomes_one_pull_request"],
        cwd=ROOT, capture_output=True, check=False,
        env={**os.environ, "GIT_DIR": str(theirs / ".git"), "GIT_WORK_TREE": str(theirs),
             "GIT_INDEX_FILE": str(theirs / ".git" / "index")})
    assert done.returncode == 0
    assert {path: path.read_bytes() for path in theirs.rglob("*") if path.is_file()} == before


def test_an_upgraded_lock_becomes_one_pull_request(repo):
    # Another's, which git lists first for the short name.
    repo.git("push", "-q", "origin", "main:refs/heads/a/lock-refresh")
    repo.upgrade(textual="8.2.8", rich="15.0.0")
    main = repo.git("ls-remote", "origin", "refs/heads/main")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    assert repo.git("diff", "--name-only", "main", "origin/lock-refresh") == "uv.lock"
    assert repo.git("show", "origin/lock-refresh:uv.lock") == lock(
        textual="8.2.8", rich="15.0.0").strip()
    assert repo.git("rev-parse", "origin/lock-refresh^") == repo.git("rev-parse", "main")
    # A chore: a feat or a fix would release a wheel that is no different.
    assert repo.git("log", "-1", "--format=%s", "origin/lock-refresh").startswith("chore(deps): ")
    assert repo.git("ls-remote", "origin", "refs/heads/main") == main
    # The identity GitHub shows as its Actions bot, and the one the job knows
    # its own commits by.
    assert repo.git("log", "-1", "--format=%an %ae %ce", "origin/lock-refresh").split() == [
        "github-actions[bot]", *2 * ["41898282+github-actions[bot]@users.noreply.github.com"]]
    listed, create = repo.asked()
    assert listed == ["pr", "list", "--head", "lock-refresh", "--base", "main",
                      "--state", "open", "--json", "number,isCrossRepository"]
    assert create == [
        "pr", "create", "--head", "lock-refresh", "--base", "main", "--title", proposer.TITLE,
        "--body", proposer.describe({"textual": "8.2.4", "rich": "14.3.4"},
                                    {"textual": "8.2.8", "rich": "15.0.0"})]


def test_an_open_pull_request_is_updated_not_joined_by_another(repo):
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    first = repo.branch()
    repo.pull_requests(7, forks=(3, 99))
    # Main moves on while the pull request waits: that is nobody's fix to it.
    repo.commit("more", "one@example.com", name="more.py")
    repo.git("push", "-q", "origin", "main")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    _, edited = repo.asked()
    assert edited == ["pr", "edit", "7", "--body", proposer.describe(
        {"textual": "8.2.4", "rich": "14.3.4"}, {"textual": "8.2.8", "rich": "14.3.4"})]
    repo.git("fetch", "-q", "origin")
    # Rebuilt on main, not stacked on what was proposed before.
    assert repo.branch() != first
    assert repo.git("rev-list", "--count", "main..origin/lock-refresh") == "1"


def test_a_merged_branch_does_not_stop_the_next_one(repo):
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    repo.git("-c", "user.name=x", "-c", "user.email=one@example.com",
             "merge", "-q", "--no-ff", "-m", "merge", "origin/lock-refresh")
    repo.git("push", "-q", "origin", "main")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0


def test_an_upgrade_that_was_merged_and_reverted_is_proposed_again(repo):
    """The merged branch still holds it, but on commits that main has too."""
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    repo.git("push", "-q", "origin", "origin/lock-refresh:refs/pull/7/head")
    repo.git("-c", "user.name=x", "-c", "user.email=one@example.com",
             "merge", "-q", "--no-ff", "-m", "merge", "origin/lock-refresh")
    repo.commit(lock(textual="8.2.4", rich="14.3.4"), "one@example.com")
    repo.git("push", "-q", "origin", "main")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    assert repo.git("rev-list", "--count", "main..origin/lock-refresh") == "1"


def test_a_current_lock_proposes_nothing(repo):
    assert repo.propose().returncode == 0
    assert ([call[:2] for call in repo.asked()], repo.branch()) == ([["pr", "list"]], "")


def test_an_open_pull_request_with_nothing_left_to_propose_is_reported(repo):
    """Main was refreshed by hand, or the release it proposes was withdrawn."""
    repo.pull_requests(7)
    assert repo.propose().returncode == 1
    assert [call[:2] for call in repo.asked()] == [["pr", "list"]]


def test_the_same_proposal_is_not_pushed_again(repo):
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    first = repo.branch()
    # As a run a week later: the same content would make another commit.
    repo.env |= {"GIT_AUTHOR_DATE": "2030-01-01T00:00:00Z",
                 "GIT_COMMITTER_DATE": "2030-01-01T00:00:00Z"}
    repo.pull_requests(7)
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    assert repo.branch() == first
    assert [call[:2] for call in repo.asked()] == [["pr", "list"], ["pr", "edit"]]


def test_the_same_lock_is_pushed_again_when_main_moved(repo):
    """Else CI on the pull request goes on testing the old main."""
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.commit("more", "one@example.com", name="more.py")
    repo.git("push", "-q", "origin", "main")
    repo.pull_requests(7)
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    assert repo.git("rev-parse", "origin/lock-refresh^") == repo.git("rev-parse", "main")


def test_a_run_that_only_pushed_is_finished_by_the_next(repo):
    repo.pull_requests(create_fails=True)
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    done = repo.propose()
    assert done.returncode == 1
    assert "gh pr create" in done.stderr
    assert "HTTP 502" in done.stderr, "what gh itself said"
    assert repo.branch()
    repo.pull_requests()
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    assert [call[:2] for call in repo.asked()] == [["pr", "list"], ["pr", "create"]]


def test_a_fix_someone_pushed_is_not_overwritten(repo):
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    repo.git("checkout", "-q", "--detach", "origin/lock-refresh")
    repo.commit("fixed", "one@example.com", name="fix.py")
    assert_kept(repo)
    # Nor without a pull request, when nothing else would hold it: 6 held other work.
    repo.git("push", "-q", "origin", ":refs/pull/7/head", "main:refs/pull/6/head")
    repo.pull_requests()
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 1


BOT = ("-c", f"user.name={proposer.AUTHOR}", "-c", f"user.email={proposer.EMAIL}")
# The committer of what is done on GitHub's own pages.
GITHUB = ("-c", "user.name=GitHub", "-c", "user.email=noreply@github.com")
PERSON = ("-c", "user.name=x", "-c", "user.email=one@example.com")


def _merge(repo: Repo, side: str, change=lambda: None, by: tuple[str, ...] = BOT) -> None:
    """Merge into HEAD, by the Actions bot unless told: what it holds can be a person's."""
    repo.git(*by, "merge", "-q", "--no-ff", "--no-commit", side)
    change()
    repo.git("add", "-A")
    repo.git(*by, "commit", "-qm", "merge")


def _add(repo: Repo, step: str, number: int) -> str:
    """One step of a branch's history on HEAD; who or what the refusal must name."""
    fix, person = f"fix{number}.py", f"person{number}@example.com"
    if step == "bot":
        repo.commit("x", proposer.EMAIL, name=f"bot{number}.py")
        return ""
    if step == "fix":
        repo.commit("x", person, name=fix)
        return person
    here = repo.git("rev-parse", "HEAD")
    if step == "side branch":
        repo.commit("x", person, name=fix)
        side = repo.git("rev-parse", "HEAD")
        repo.git("checkout", "-q", "--detach", here)
        _merge(repo, side)
        return person
    # Main moves on, and is merged in as GitHub's "Update branch" does.
    repo.git("checkout", "-q", "main")
    repo.commit("x", "one@example.com", name=f"main{number}.py")
    repo.git("checkout", "-q", "--detach", here)
    if step == "update":
        _merge(repo, "main")
        return ""
    _merge(repo, "main", lambda: (repo.clone / fix).write_text("x"))
    return fix


def _refusal(repo: Repo, monkeypatch, pull_request: str) -> str:
    """Push HEAD as the branch, and say why the script leaves it, "" if it does not.
    GitHub keeps what an ended pull request 5 held: all but the newest commit."""
    head = repo.git("rev-parse", "HEAD")
    repo.git("push", "-qf", "origin", "main", "HEAD:refs/heads/lock-refresh",
             "HEAD^:refs/pull/5/head")
    repo.git("checkout", "-q", "main")
    monkeypatch.chdir(repo.clone)
    try:
        proposer._refuse_others_work(head, pull_request)
    except proposer.RefusedError as refused:
        return str(refused)
    return ""


@pytest.mark.parametrize("pull_request", ["", "7"])
def test_someones_work_is_seen_wherever_it_is_on_the_branch(repo, monkeypatch, pull_request):
    """Each history of three steps in which nobody, or one person, added something."""
    ours, theirs = ("bot", "update"), ("fix", "fix in a merge", "side branch")
    histories = [steps for steps in itertools.product(ours + theirs, repeat=3)
                 if sum(step in theirs for step in steps) <= 1]
    assert len(histories) == 8 + 3 * 3 * 4
    start = repo.git("rev-parse", "main")
    for steps in histories:
        repo.git("checkout", "-q", "-B", "main", start)
        repo.git("checkout", "-q", "--detach")
        named = [name for number, step in enumerate(steps) if (name := _add(repo, step, number))]
        said = _refusal(repo, monkeypatch, pull_request)
        assert bool(said) == bool(named), steps
        assert all(name in said for name in named), (steps, said)


def test_everyones_work_is_named(repo, monkeypatch):
    repo.git("checkout", "-q", "--detach")
    named = [_add(repo, step, number) for number, step in enumerate(
        ("fix", "fix in a merge", "side branch", "fix", "fix in a merge"))]
    said = _refusal(repo, monkeypatch, "7")
    assert [name for name in named if name not in said] == []


@pytest.mark.parametrize("pull_request", ["", "7"])
@pytest.mark.parametrize("name, email", [
    ("x", "one@example.com"),
    ("GitHub", "noreply@github.com"),  # the committer of what is done on its pages
    ("x", "1+one@users.noreply.github.com"),
    ("dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com"),
    ("x", "9" + proposer.EMAIL),
    (proposer.AUTHOR, "one@example.com"),
])
def test_only_the_actions_bots_own_address_is_the_jobs(
        repo, monkeypatch, name, email, pull_request):
    repo.git("checkout", "-q", "--detach")
    repo.commit("x", proposer.EMAIL, name="a.py")
    (repo.clone / "a.py").write_text("fixed")
    repo.git("-c", f"user.name={name}", "-c", f"user.email={email}", "commit", "-qam", "x",
             f"--author={proposer.AUTHOR} <{proposer.EMAIL}>")
    assert email in _refusal(repo, monkeypatch, pull_request)


@pytest.mark.parametrize("pull_request, by", [
    ("", BOT), ("7", BOT), ("7", PERSON), ("", GITHUB), ("7", GITHUB)])
@pytest.mark.parametrize("command", [
    "echo x > new.py", "echo x > old.py", "rm old.py", "mv old.py new.py", "chmod +x old.py",
    "ln -sf uv.lock old.py", "echo x > uv.lock", "mkdir 'a b' && echo x > 'a b/c.py'"])
def test_any_change_made_in_a_merge_is_work(repo, monkeypatch, command, pull_request, by):
    repo.commit("old\n" * 9, "one@example.com", name="old.py")
    repo.git("checkout", "-q", "--detach")
    repo.commit("x", proposer.EMAIL, name="bot.py")
    here = repo.git("rev-parse", "HEAD")
    repo.git("checkout", "-q", "main")
    repo.commit("more", "one@example.com", name="more.py")
    repo.git("checkout", "-q", "--detach", here)
    _merge(repo, "main", lambda: subprocess.run(command, shell=True, cwd=repo.clone, check=True),
           by)
    assert _refusal(repo, monkeypatch, pull_request)


def test_a_branch_whose_pull_request_ended_is_replaced(repo):
    """Merged (squashed, even) or closed: GitHub keeps what it held, fixes and all."""
    repo.git("checkout", "-q", "--detach")
    repo.commit("fixed", "one@example.com", name="fix.py")
    repo.git("push", "-q", "origin", "HEAD:refs/heads/lock-refresh", "HEAD:refs/pull/12/head",
             "main:refs/pull/6/head", "main:refs/pull/20/head")
    theirs = repo.branch()
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    assert repo.branch() != theirs


def test_a_fix_amended_into_the_jobs_commit_is_not_overwritten(repo):
    """An amend keeps the author, so only the committer tells."""
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.git("fetch", "-q", "origin")
    repo.git("checkout", "-q", "--detach", "origin/lock-refresh")
    (repo.clone / "uv.lock").write_text(lock(textual="8.2.5", rich="14.3.4"))
    repo.git("-c", "user.name=x", "-c", "user.email=one@example.com",
             "commit", "-q", "-a", "--amend", "--no-edit")
    assert_kept(repo)


@pytest.mark.parametrize("name", ["fix.py", "uv.lock"])
def test_a_fix_made_in_a_merge_is_not_overwritten(repo, name):
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    repo.commit("more", "one@example.com", name="more.py")
    repo.git("push", "-q", "origin", "main")
    repo.git("fetch", "-q", "origin")
    repo.git("checkout", "-q", "--detach", "origin/lock-refresh")
    repo.git("-c", "user.name=x", "-c", "user.email=x@example.com",
             "merge", "-q", "--no-ff", "--no-commit", "main")
    repo.commit(lock(textual="8.2.5", rich="14.3.4"), "one@example.com", name=name)
    assert_kept(repo, name)


def assert_kept(repo: Repo, names: str = "one@example.com") -> None:
    """Push HEAD to the open pull request; the next run must leave it as it is,
    and say what it found: who committed, or the file a merge changed."""
    # GitHub keeps refs/pull/7/head at an open pull request's newest commit.
    repo.git("push", "-qf", "origin", "HEAD:lock-refresh", "HEAD:refs/pull/7/head")
    repo.pull_requests(7)
    theirs = repo.branch()
    repo.git("checkout", "-q", "main")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    done = repo.propose()
    assert done.returncode == 1
    assert names in done.stderr
    assert repo.branch() == theirs
    assert [call[:2] for call in repo.asked()] == [["pr", "list"]]


def test_a_forks_pull_request_of_that_name_is_not_ours(repo):
    repo.pull_requests(forks=(99,))
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0
    assert [call[:2] for call in repo.asked()] == [["pr", "list"], ["pr", "create"]]


def test_updating_the_branch_from_main_is_not_someones_work(repo):
    """Even where main changed the lock too, as each release does (its own version)."""
    between = {f"p{n}": "1.0" for n in range(4)}
    repo.commit(lock(a="1.0", **between, z="1.0"), "one@example.com")
    repo.git("push", "-q", "origin", "main")
    repo.upgrade(a="1.0", **between, z="1.1")
    assert repo.propose().returncode == 0
    repo.commit(lock(a="1.0.1", **between, z="1.0"), "one@example.com")
    repo.git("push", "-q", "origin", "main")
    repo.git("fetch", "-q", "origin")
    repo.git("checkout", "-q", "--detach", "origin/lock-refresh")
    repo.git("-c", "user.name=x", "-c", "user.email=one@example.com",
             "merge", "-q", "--no-ff", "-m", "update", "main")
    repo.git("push", "-q", "origin", "HEAD:lock-refresh")
    repo.pull_requests(7)
    repo.git("checkout", "-q", "main")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 0


def test_a_push_that_came_in_between_is_not_overwritten(repo, monkeypatch):
    """The look at the branch says there is none; by the push there is one."""
    repo.git("push", "-q", "origin", "HEAD:refs/heads/lock-refresh")
    theirs = repo.branch()
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    monkeypatch.chdir(repo.checkout())
    monkeypatch.setattr(proposer, "_branch_head", lambda: "")
    monkeypatch.setattr(proposer, "_open_pull_request", lambda: "")
    with pytest.raises(subprocess.CalledProcessError) as failed:
        proposer.propose()
    assert failed.value.cmd[:2] == ("git", "push")
    assert (repo.asked(), repo.branch()) == ([], theirs)


@pytest.mark.parametrize("pull_request", ["", "7"])
def test_a_push_at_any_moment_of_the_run_is_not_overwritten(repo, monkeypatch, pull_request):
    """The branch was the job's own when it looked. A fix comes before the next
    command it runs, or the one after, and so on up to its own push."""
    repo.upgrade(textual="8.2.6", rich="14.3.4")
    assert repo.propose().returncode == 0
    ours = repo.branch()
    repo.git("fetch", "-q", "origin")
    repo.git("checkout", "-q", "--detach", "origin/lock-refresh")
    repo.commit("fixed", "one@example.com", name="fix.py")
    theirs = repo.git("rev-parse", "HEAD")
    monkeypatch.setattr(proposer, "_open_pull_request", lambda: pull_request)
    run, moments = proposer._run, []

    def run_while_someone_pushes(*command):
        if ran and ran[-1] == ("git", "ls-remote", "origin", "refs/heads/lock-refresh") or after:
            after.append(command)
        if len(after) == moment:
            repo.git("push", "-q", "origin", f"{theirs}:refs/heads/lock-refresh")
        ran.append(command)
        return run(*command)

    monkeypatch.setattr(proposer, "_run", run_while_someone_pushes)
    while not moments or moments[-1] != ("git", "push"):
        moment, ran, after = len(moments) + 1, [], []
        repo.git("push", "-qf", "origin", f"{ours}:refs/heads/lock-refresh")
        repo.upgrade(textual="8.2.8", rich="14.3.4")
        monkeypatch.chdir(repo.checkout())
        with pytest.raises(subprocess.CalledProcessError) as failed:
            proposer.propose()
        assert failed.value.cmd[:2] == ("git", "push"), after
        assert repo.branch() == theirs, after
        moments.append(after[moment - 1][:2])
    # The check, the lock's old text, the commit, whether to push, and the push.
    assert {("git", "fetch"), ("git", "log"), ("git", "show")} <= set(moments)
    assert moments.count(("git", "push")) == 1


@pytest.mark.parametrize("upgraded", [True, False])
def test_a_changed_file_of_the_repo_is_refused(repo, upgraded):
    """One git lists before the lock, and whose name ends as the lock's does."""
    repo.commit("old", "one@example.com", name="an-uv.lock")
    repo.git("push", "-q", "origin", "main")
    if upgraded:
        repo.upgrade(textual="8.2.8", rich="14.3.4")
    repo.new["an-uv.lock"] = "new"
    done = repo.propose()
    assert done.returncode == 1
    assert "an-uv.lock" in done.stderr
    assert repo.branch() == ""


def test_another_changed_file_is_refused(repo):
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    repo.new["stray.py"] = "x"
    done = repo.propose()
    assert done.returncode == 1
    assert "stray.py" in done.stderr
    assert ([call[:2] for call in repo.asked()], repo.branch()) == ([["pr", "list"]], "")


def test_a_gh_that_fails_is_a_failed_run(repo):
    (repo.bin / "gh").write_text("#!/bin/sh\nexit 4\n")
    repo.upgrade(textual="8.2.8", rich="14.3.4")
    assert repo.propose().returncode == 1


def test_the_body_puts_what_may_break_first():
    old = {"a": "1.2.3", "b": "0.4.1", "c": "0.4.1", "d": "2.0", "gone": "1.0", "same": "1.0",
           "lost": "3.1"}
    new = {"a": "1.9.0", "b": "0.5.0", "c": "0.4.2", "d": "3.0", "new": "0.1", "same": "1.0",
           "extra": "1.0"}
    lines = [line for line in proposer.describe(old, new).splitlines()
             if line.startswith(("- ", "**"))]
    assert lines == [
        "**May break (a new major, or a new 0.x)**", "- b 0.4.1 -> 0.5.0", "- d 2.0 -> 3.0",
        "**Other updates**", "- a 1.2.3 -> 1.9.0", "- c 0.4.1 -> 0.4.2",
        "**Added**", "- extra 1.0", "- new 0.1", "**Removed**", "- gone 1.0", "- lost 3.1",
    ]


@pytest.mark.parametrize("old, new, may_break", [
    ("14.3.4", "15.0.0", True), ("14.3.4", "14.10.0", False), ("1.9", "10.0", True),
    ("14.3", "24.0", True),
    ("0.27.2", "0.28.1", True), ("0.27.2", "0.27.10", False), ("0.1.5", "0.10.0", True),
    ("0.9", "1.0", True), ("26.1", "26.4", False), ("2026.4.9", "2026.12.1", False),
    ("7", "8", True), ("10.2", "1.9", True), ("1.0", "?", True),
    ("2.5, 3.0", "3.0", True), ("3.0", "2.5, 3.0", True), ("2.5, 3.0", "2.5", True),
    ("10.1, 20.1", "10.2, 20.5", False), ("0.27, 1.0", "0.28, 1.0", True),
])
def test_what_may_break_is_said_of_real_versions(old, new, may_break):
    """A new major may, and below 1.0 a new minor, in any version held."""
    heading = "May break (a new major, or a new 0.x)" if may_break else "Other updates"
    assert proposer.describe({"a": old}, {"a": new}).split("\n\n")[2:] == [
        f"**{heading}**\n- a {old} -> {new}\n"]


def test_one_of_several_versions_moving_a_major_may_break():
    def kinds(before, after):
        said = proposer.describe({"a": before}, {"a": after})
        return [line[:9] for line in said.splitlines() if line.startswith("**")]

    assert kinds("1.0, 2.0", "1.0, 3.0") == kinds("2.5", "2.5, 3.0") == ["**May bre"]
    assert kinds("1.0, 3.0", "2.0, 3.0") == ["**May bre"]
    assert kinds("1.0, 2.0, 3.0", "1.0, 2.0, 4.0") == ["**May bre"]
    assert kinds("1.0, 2.0", "1.1, 2.0") == ["**Other u"]


def test_the_body_names_only_the_kinds_of_change_there_are():
    said = proposer.describe({"a": "1.0"}, {"a": "1.1"})
    assert [line for line in said.splitlines() if line.startswith("**")] == ["**Other updates**"]
    # uv may only write the lock differently: say so, rather than list nothing.
    rewritten = proposer.describe({"a": "1.0"}, {"a": "1.0"})
    assert "**" not in rewritten
    assert len(rewritten.split("\n\n")) == len(said.split("\n\n"))
    # A package only added or only removed is a change as well.
    added = proposer.describe({"a": "1.0"}, {"a": "1.0", "b": "1.0"})
    removed = proposer.describe({"a": "1.0", "b": "1.0"}, {"a": "1.0"})
    last = [text.split("\n\n")[-1] for text in (added, removed)]
    assert last == ["**Added**\n- b 1.0\n", "**Removed**\n- b 1.0\n"]


def test_it_reads_the_lock_uv_writes():
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    held = proposer.versions(text)
    assert held.keys() == {package["name"] for package in tomllib.loads(text)["package"]}
    assert {"nthlayer-common", "structlog", "httpx"} <= held.keys()
    # A lock may hold one package twice, for two platforms or Pythons.
    assert proposer.versions(lock(a="1.0") + lock(a="2.0").replace("version = 1\n", "")) == {
        "a": "1.0, 2.0"}
    # uv leaves the version out for a path source whose project computes it.
    assert proposer.versions('[[package]]\nname = "a"\nsource = { editable = "../a" }\n') == {
        "a": "?"}


def _workflow(name: str = "lock-refresh.yml") -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _steps() -> list[dict]:
    """workers, floor, common, uv, upgrade, token, propose."""
    (job,) = _workflow()["jobs"].values()
    return job["steps"]


def test_the_refresh_is_set_up_as_ci_is():
    """CI passes with these steps, so what the refresh locks is what CI installs."""
    workers, floor, common, uv, *_ = _steps()
    # CI also checks out opensrm, whose examples a test reads; the lock has no use for it.
    ci_workers, ci_floor, ci_common, _, ci_uv, *_ = _workflow("ci.yml")["jobs"]["test"]["steps"]
    # The whole of main, not the pull request CI is on: the script compares them.
    assert workers == ci_workers | {"with": ci_workers["with"] | {
        "ref": "main", "fetch-depth": 0, "persist-credentials": False}}
    assert common == ci_common | {"with": ci_common["with"] | {"persist-credentials": False}}
    assert floor == ci_floor
    assert uv["uses"].partition("@")[0] == ci_uv["uses"].partition("@")[0]
    # Off by name: setup-uv caches by default on GitHub's runners, and a job
    # that is given a token must not resolve from what other jobs wrote.
    assert uv == {"name": ci_uv["name"], "uses": uv["uses"], "with": {"enable-cache": False}}


def test_the_upgrade_runs_in_workers_and_builds_no_package():
    """In the sibling it would find nothing to propose, each week, and succeed."""
    workers, _, _, _, upgrade, _, propose = _steps()
    assert upgrade["run"] == "uv lock --upgrade --no-build"
    assert upgrade["working-directory"] == propose["working-directory"] == workers["with"]["path"]


def test_the_token_exists_only_after_the_upgrade():
    # In this order: nothing is downloaded once there is a token.
    *_, upgrade, token, propose = _steps()
    assert upgrade["run"].startswith("uv lock")
    assert propose["env"] == {"GH_TOKEN": "${{ steps.app-token.outputs.token }}"}
    # The checkout left git no credentials; this hands it GH_TOKEN for the push.
    assert propose["run"].splitlines() == ["gh auth setup-git", "python3 scripts/propose_lock.py"]
    # The release App's, as release-please.yml has it: with GITHUB_TOKEN the pull
    # request would open without CI. Here with no more than it needs.
    (release,) = _workflow("release-please.yml")["jobs"].values()
    released = release["steps"][0]
    assert released["id"] == "app-token"
    assert token == released | {"with": released["with"] | {
        "permission-contents": "write", "permission-pull-requests": "write"}}
    assert _workflow()["permissions"] == {"contents": "read"}


def test_it_runs_each_week_and_nothing_hides_a_failure():
    workflow = _workflow()
    # PyYAML reads the key `on` as True. Mondays, 05:23 UTC.
    assert workflow[True] == {"schedule": [{"cron": "23 5 * * 1"}], "workflow_dispatch": None}
    # Two at once would replace each other's branch; a hung one must end.
    assert workflow["concurrency"] == {"group": "lock-refresh"}
    (job,) = workflow["jobs"].values()
    assert 5 <= job["timeout-minutes"] <= 30
    # No env, defaults, shell, if or continue-on-error: any could make the
    # upgrade find nothing, or a failed step pass.
    assert workflow.keys() == {"name", True, "permissions", "concurrency", "jobs"}
    assert job.keys() == {"runs-on", "timeout-minutes", "steps"}
    *_, upgrade, token, propose = job["steps"]
    assert upgrade.keys() == {"name", "working-directory", "run"}
    assert token.keys() == {"uses", "id", "with"}
    assert propose.keys() == {"name", "working-directory", "env", "run"}


def test_dependabot_is_not_asked_for_what_it_cannot_read():
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
    (entry,) = config["updates"]
    assert (entry["package-ecosystem"], entry["directory"]) == ("github-actions", "/")
    # Without these two it proposes nothing, and the pinned actions only grow older.
    assert (config["version"], entry["schedule"]["interval"]) == (2, "weekly")
    # A new setting could stop it as well: a limit of 0, an ignore.
    assert config.keys() == {"version", "updates"}
    assert entry.keys() == {"package-ecosystem", "directory", "schedule", "labels", "groups"}
    # Together the groups' update types are every kind, for every action.
    assert sorted((group["patterns"], group["update-types"])
                  for group in entry["groups"].values()) == [
        (["*"], ["major"]), (["*"], ["patch", "minor"])]


def test_the_lint_rules_are_named():
    """Ruff's default set changes between versions; a refresh must not change ours."""
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["tool"]["ruff"]["lint"]["select"] == [
        "E4", "E7", "E9", "F", "I", "UP", "SIM", "B"]
