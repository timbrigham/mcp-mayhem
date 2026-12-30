"""push(branch, commit=<id>) publishes a branch up to one commit and nothing above it.

Asked for by Tim 2026-12-29. Every refusal here asserts on the REMOTE as well as the message:
the harm would be a ref that moved. The remote is a real bare repository.
"""

import subprocess

import pytest

from core import ledger as ledger_client
from core.errors import RefusalError
from core.gitio import Git


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def _commit(repo, name):
    (repo / f"{name}.txt").write_text(name + "\n", encoding="utf-8")
    _git(repo, "add", f"{name}.txt")
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def three(repo):
    """Three unpublished commits on illustrated, oldest first."""
    return [_commit(repo, n) for n in ("one", "two", "three")]


@pytest.fixture
def remote_tip(tmp_path):
    return lambda: _git(tmp_path / "remote.git", "rev-parse", "illustrated")


@pytest.fixture
def ledger(monkeypatch):
    """Clears only ranges ending at an id in `cleared`, and records what it was asked."""
    class L:
        cleared, asked = set(), []
    L.cleared, L.asked = set(), []

    def can_push(rev_range, *a, **k):
        L.asked.append(rev_range)
        ok = rev_range.split("..")[-1] in L.cleared
        return {"ok": True, "allowed": ok, "range": rev_range, "commits_in_range": 1,
                "blocking_count": 0 if ok else 1, "tip": "t", "admitted": ["build"],
                "admission_state": "SET", "not_gating": [], "config_sha": "p",
                "commits": [], "line": "ALLOWED" if ok else "REFUSED"}
    monkeypatch.setattr(ledger_client, "can_push", can_push)
    return L


def test_the_remote_moves_to_exactly_that_commit_and_local_does_not_move(
        robot, repo, three, ledger, remote_tip):
    ledger.cleared = {three[1]}
    (repo / "tracked.txt").write_text("PRECIOUS EDIT\n", encoding="utf-8")
    out = robot.push("illustrated", commit=three[1], reason="r")
    assert out["decision"] == "allowed", out
    assert remote_tip() == three[1]
    assert _git(repo, "rev-parse", "illustrated") == three[2]
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "PRECIOUS EDIT\n"
    assert out["pushed_commit"] == three[1] and out["head"] == three[2]
    assert out["held_back"] == {"total": 1, "commits": [three[2]], "truncated": False}
    assert robot.push_status()["pushed_commit"] == three[1]


def test_a_newer_uncleared_commit_does_not_block_the_last_good_one(
        robot, repo, ledger, remote_tip):
    """Tim, 2026-12-29: a commit added almost immediately afterwards may invalidate the checks at
    the tip, and it is "still okay to push to the last known good position"."""
    good = _commit(repo, "good")
    ledger.cleared = {good}
    _commit(repo, "newer")
    with pytest.raises(RefusalError, match="admission set is not satisfied"):
        robot.push("illustrated", reason="r")
    assert robot.push("illustrated", commit=good, reason="r")["decision"] == "allowed"
    assert remote_tip() == good


def test_the_rest_can_follow_with_an_ordinary_push(robot, three, ledger, remote_tip):
    ledger.cleared = {three[0], "illustrated"}
    robot.push("illustrated", commit=three[0], reason="r")
    out = robot.push("illustrated", reason="r")
    assert remote_tip() == three[2]
    assert "pushed_commit" not in out and "pushed_commit" not in robot.push_status()


def test_a_short_id_is_resolved_and_the_ledger_is_asked_about_the_full_one(
        robot, three, ledger, remote_tip):
    ledger.cleared = {three[0]}
    robot.push("illustrated", commit=three[0][:10].upper(), reason="r")
    assert remote_tip() == three[0]
    assert ledger.asked == [f"origin/illustrated..{three[0]}"]


def test_a_cleared_branch_tip_does_not_clear_an_earlier_commit(
        robot, three, ledger, remote_tip):
    before = remote_tip()
    ledger.cleared = {"illustrated", three[2]}
    with pytest.raises(RefusalError, match="admission set is not satisfied"):
        robot.push("illustrated", commit=three[1], reason="r")
    assert remote_tip() == before


@pytest.mark.parametrize("bad", ["+{0}", "{0}:illustrated", "+{0}:refs/heads/illustrated",
                                 "-f", "--force", "HEAD", "HEAD~1", "illustrated", "",
                                 "{0}\n", "{0}..{1}", "abc", 5])
def test_anything_but_a_commit_id_is_refused(robot, three, ledger, remote_tip, monkeypatch, bad):
    before = remote_tip()
    monkeypatch.setattr(ledger_client, "can_push", lambda *a, **k: pytest.fail("reached ledger"))
    value = bad.format(*three) if isinstance(bad, str) else bad
    with pytest.raises(RefusalError, match="is not a commit id"):
        robot.push("illustrated", commit=value, reason="r")
    assert remote_tip() == before


@pytest.mark.parametrize("branch", ["+illustrated", "illustrated:illustrated"])
def test_refspec_syntax_in_branch_is_still_refused_with_a_commit(
        robot, three, ledger, remote_tip, branch):
    before = remote_tip()
    ledger.cleared = set(three)
    with pytest.raises(RefusalError, match="not the name of a local branch"):
        robot.push(branch, commit=three[0], reason="r")
    assert remote_tip() == before


def test_a_branch_named_like_an_id_is_not_taken_for_one(robot, repo, three, ledger, remote_tip):
    before = remote_tip()
    _git(repo, "branch", "abcdef1", three[1])
    ledger.cleared = set(three)
    with pytest.raises(RefusalError, match="does not identify one commit"):
        robot.push("illustrated", commit="abcdef1", reason="r")
    assert remote_tip() == before


def test_an_unknown_id_is_refused(robot, three, ledger, remote_tip):
    before = remote_tip()
    with pytest.raises(RefusalError, match="does not identify one commit"):
        robot.push("illustrated", commit="0123456789" * 4, reason="r")
    assert remote_tip() == before


def test_a_commit_from_another_branch_is_refused(robot, repo, three, ledger, remote_tip):
    before = remote_tip()
    _git(repo, "checkout", "-q", "-b", "private/notes")
    secret = _commit(repo, "secret")
    _git(repo, "checkout", "-q", "illustrated")
    ledger.cleared = {secret}
    with pytest.raises(RefusalError, match="is not on the local branch"):
        robot.push("illustrated", commit=secret, reason="r")
    assert remote_tip() == before


def test_an_already_published_commit_is_named_not_passed_as_an_empty_range(
        robot, repo, three, ledger, remote_tip):
    ledger.cleared = set(three)
    robot.push("illustrated", commit=three[1], reason="r")
    for published in (three[1], three[0]):
        with pytest.raises(RefusalError, match="nothing to push"):
            robot.push("illustrated", commit=published, reason="r")
    assert remote_tip() == three[1]


def test_a_diverged_remote_is_not_overwritten(robot, repo, three, ledger, remote_tip, tmp_path):
    """A colleague pushed since the last fetch, so only the remote can know. No force: it says no."""
    colleague = tmp_path / "colleague"
    _git(tmp_path, "clone", "-q", "-b", "illustrated", str(tmp_path / "remote.git"), str(colleague))
    _git(colleague, "config", "user.email", "c@e.invalid")
    _git(colleague, "config", "user.name", "c")
    theirs = _commit(colleague, "theirs")
    _git(colleague, "push", "-q", "origin", "illustrated")
    ledger.cleared = {three[0]}
    out = robot.push("illustrated", commit=three[0], reason="r")
    assert out["decision"] == "failed" and out["published"] is False, out
    assert remote_tip() == theirs


def test_a_push_that_landed_before_the_connection_died_reads_as_published(
        robot, three, ledger, remote_tip, monkeypatch):
    """The remote is compared with the commit SENT. Compared with HEAD, this said 'nothing was
    published' about a commit that was."""
    ledger.cleared = {three[0]}
    real = Git.run

    def run(self, argv, *a, **k):
        res = real(self, argv, *a, **k)
        if argv[0] == "push":
            assert res.ok, res.output
            return type(res)(**{**res.__dict__, "exit_code": 128})
        return res
    monkeypatch.setattr(Git, "run", run)
    out = robot.push("illustrated", commit=three[0], reason="r")
    assert remote_tip() == three[0]
    assert out["decision"] == "failed" and out["published"] is True, out


def test_the_nested_repo_refuses_a_chosen_commit(robot, repo, three):
    nested = repo / ".claude-local"
    nested.mkdir()
    _git(nested, "init", "-q", "-b", "illustrated")
    _git(nested, "config", "user.email", "t@e.invalid")
    _git(nested, "config", "user.name", "t")
    inner = _commit(nested, "inner")
    with pytest.raises(RefusalError, match="only be pushed on the main repo"):
        robot.push("illustrated", commit=inner, repo_mode=".claude-local", reason="r")
