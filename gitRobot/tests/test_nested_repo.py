"""`.claude-local` is a SEPARATE repository with its own remote and its own history.

The same verbs apply to it — stage, commit, push — they simply must not overlap
with the production repo. Two rules follow, and both are asserted here:

  * it has **no gate pipeline of its own** and no verdicts in the ledger, so `push`
    there requires no inventory. Demanding a verdict from a pipeline that does not
    exist would make the operation permanently unreachable rather than safe.
  * its contents must **never enter the production repo**. Prod ignores the
    directory, but a refusal that says *why* beats a git error that says
    "ignored".
"""

import subprocess

import pytest

from core.errors import RefusalError


LOCAL = ".claude-local"


# -- the full flow works there ------------------------------------------------

def test_stage_commit_push_all_work_on_the_nested_repo(robot, nested_local, tmp_path):
    (nested_local / "notes.md").write_text("private notes\nplus more\n", encoding="utf-8")
    assert robot.stage(["-A"], repo_mode=LOCAL)["decision"] == "allowed"

    msg = tmp_path / "m.txt"
    msg.write_text("update notes\n", encoding="utf-8")
    result = robot.commit(str(msg), reason="sync notes", repo_mode=LOCAL)
    assert result["decision"] == "allowed" and result["ok"]

    pushed = robot.push("master", reason="back up private notes", repo_mode=LOCAL)
    assert pushed["decision"] == "allowed" and pushed["ok"]


def test_push_there_needs_no_verdict(robot, nested_local, tmp_path, ledger_refuses):
    """The main repo refuses without a satisfied admission set; this repo has no
    pipeline, no verdicts and nothing to record them against. Demanding an inventory
    here would make the operation permanently unreachable rather than safe."""
    with pytest.raises(RefusalError, match="admission set is not satisfied"):
        robot.push("illustrated", reason="main needs a verdict")
    assert robot.push("master", reason="local does not",
                      repo_mode=LOCAL)["decision"] == "allowed"


def test_commit_there_runs_no_gate(robot, nested_local, tmp_path):
    """No pipeline exists there, so a missing one must not be reported as a failure."""
    (nested_local / "notes.md").write_text("changed\n", encoding="utf-8")
    robot.stage(["-A"], repo_mode=LOCAL)
    msg = tmp_path / "m.txt"
    msg.write_text("no gate here\n", encoding="utf-8")
    result = robot.commit(str(msg), repo_mode=LOCAL)
    assert result["decision"] == "allowed"
    assert not result.get("gates")


def test_reads_target_the_nested_repo(robot, nested_local):
    out = robot.read("log", ["-1", "--pretty=%s"], repo_mode=LOCAL)["output"]
    assert "initial" in out
    assert robot.read("rev-parse", ["--abbrev-ref", "HEAD"],
                      repo_mode=LOCAL)["output"] == "master"


# -- the audit must name the tree that was touched ----------------------------

def test_the_audit_records_the_nested_repo_not_the_main_one(robot, nested_local, tmp_path):
    """A log that recorded the main repo's HEAD for a nested write would be a log
    that lies about what happened."""
    (nested_local / "notes.md").write_text("x\n", encoding="utf-8")
    robot.stage(["-A"], repo_mode=LOCAL)
    record = robot.audit.read()[-1]
    assert record["args"]["repo"] == LOCAL
    assert record["branch"] == "master"                  # the nested branch
    assert record["head"] != robot.git.head()            # not the main repo's HEAD


# -- the overlap rule ---------------------------------------------------------

@pytest.mark.parametrize("path", [".claude-local/notes.md", ".claude-local",
                                  "./.claude-local/sub/x.md", ".claude-local\\notes.md"])
def test_staging_a_nested_path_into_prod_is_refused(robot, nested_local, path):
    """The two histories are deliberately disjoint. Prod ignores the directory, but a
    refusal that says WHY beats a git error that says "ignored"."""
    with pytest.raises(RefusalError, match="SEPARATE repository") as exc:
        robot.stage([path])
    assert f"repo_mode='{LOCAL}'" in exc.value.alternative


def test_the_nested_repo_is_still_reachable_by_its_own_mode(robot, nested_local):
    """The overlap guard must not break the legitimate path it points at."""
    (nested_local / "notes.md").write_text("y\n", encoding="utf-8")
    assert robot.stage(["notes.md"], repo_mode=LOCAL)["decision"] == "allowed"


def test_an_unknown_repo_mode_is_still_refused(robot, nested_local):
    from core.errors import UsageError
    with pytest.raises(UsageError, match="does not accept repository paths"):
        robot.push("master", reason="r", repo_mode="C:/Workspace/SomethingElse")


# -- the remote moves on its own: take its commits in before pushing ---------------------------
#
# Added 2026-12-15. A scheduled cloud job commits straight to the nested repo's remote every day,
# so a backup push from a session was rejected non-fast-forward almost every time, and `merge`
# (the main repo's gated verb) has no repo_mode to fix it with.

def _remote_commit(nested_local, tmp_path, path, text, name="other"):
    """Commit `path` to the nested repo's remote from a second clone, as the cloud job does."""
    bare = tmp_path / "ZeroParadoxLocal.git"
    other = tmp_path / name
    if not other.exists():
        subprocess.run(["git", "clone", "-q", str(bare), str(other)], check=True,
                       capture_output=True)
        for k, v in (("user.name", "cloud"), ("user.email", "cloud@example.invalid")):
            subprocess.run(["git", "config", k, v], cwd=str(other), check=True)
    (other / path).parent.mkdir(parents=True, exist_ok=True)
    (other / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(other), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", f"cloud: {path}"], cwd=str(other), check=True,
                   capture_output=True)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:master"], cwd=str(other), check=True,
                   capture_output=True)


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True,
                          text=True).stdout.strip()


def _local_commit(robot, nested_local, tmp_path, path, text):
    (nested_local / path).write_text(text, encoding="utf-8")
    robot.stage([path], repo_mode=LOCAL)
    msg = tmp_path / "m.txt"
    msg.write_text(f"local: {path}\n", encoding="utf-8")
    assert robot.commit(str(msg), reason="local work", repo_mode=LOCAL)["ok"]


def test_a_remote_that_moved_on_is_merged_in_and_the_push_lands(robot, nested_local, tmp_path):
    assert robot.push("master", reason="first backup", repo_mode=LOCAL)["ok"]
    _remote_commit(nested_local, tmp_path, "leads/day1.md", "leads\n")
    _local_commit(robot, nested_local, tmp_path, "notes.md", "local edit\n")
    # another session's uncommitted work on a path the remote did NOT touch must survive
    (nested_local / "wip.md").write_text("someone else's draft\n", encoding="utf-8")

    pushed = robot.push("master", reason="backup after the cloud job ran", repo_mode=LOCAL)

    assert pushed["ok"] and pushed["decision"] == "allowed"
    assert pushed["integrated"]["behind"] == 1
    assert pushed["integrated"]["incoming_paths"] == ["leads/day1.md"]
    assert (nested_local / "leads" / "day1.md").exists()
    assert (nested_local / "wip.md").read_text(encoding="utf-8") == "someone else's draft\n"
    bare = tmp_path / "ZeroParadoxLocal.git"
    assert _git(bare, "rev-parse", "master") == _git(nested_local, "rev-parse", "HEAD")


def test_nothing_to_take_in_reports_zero(robot, nested_local, tmp_path):
    assert robot.push("master", reason="first", repo_mode=LOCAL)["ok"]
    _local_commit(robot, nested_local, tmp_path, "notes.md", "again\n")
    pushed = robot.push("master", reason="second", repo_mode=LOCAL)
    assert pushed["ok"] and pushed["integrated"] == {"behind": 0}


def test_incoming_path_with_uncommitted_work_here_is_refused_untouched(robot, nested_local,
                                                                       tmp_path):
    assert robot.push("master", reason="first", repo_mode=LOCAL)["ok"]
    _remote_commit(nested_local, tmp_path, "leads/day1.md", "remote version\n")
    (nested_local / "leads").mkdir()
    (nested_local / "leads" / "day1.md").write_text("a session's draft\n", encoding="utf-8")
    before = _git(nested_local, "rev-parse", "HEAD")

    with pytest.raises(RefusalError, match="uncommitted work here"):
        robot.push("master", reason="backup", repo_mode=LOCAL)

    assert _git(nested_local, "rev-parse", "HEAD") == before
    assert (nested_local / "leads" / "day1.md").read_text(encoding="utf-8") == "a session's draft\n"


def test_a_conflicting_merge_is_aborted_and_refused(robot, nested_local, tmp_path):
    assert robot.push("master", reason="first", repo_mode=LOCAL)["ok"]
    _remote_commit(nested_local, tmp_path, "notes.md", "the remote's notes\n")
    _local_commit(robot, nested_local, tmp_path, "notes.md", "this machine's notes\n")
    before = _git(nested_local, "rev-parse", "HEAD")

    with pytest.raises(RefusalError, match="failed and was aborted"):
        robot.push("master", reason="backup", repo_mode=LOCAL)

    assert _git(nested_local, "rev-parse", "HEAD") == before
    assert _git(nested_local, "status", "--porcelain") == ""
    assert subprocess.run(["git", "rev-parse", "--verify", "--quiet", "MERGE_HEAD"],
                          cwd=str(nested_local)).returncode != 0


def test_staged_work_blocks_the_merge_rather_than_riding_in_it(robot, nested_local, tmp_path):
    assert robot.push("master", reason="first", repo_mode=LOCAL)["ok"]
    _remote_commit(nested_local, tmp_path, "leads/day1.md", "leads\n")
    (nested_local / "staged.md").write_text("half done\n", encoding="utf-8")
    robot.stage(["staged.md"], repo_mode=LOCAL)
    before = _git(nested_local, "rev-parse", "HEAD")
    with pytest.raises(RefusalError, match="swept into the merge commit"):
        robot.push("master", reason="backup", repo_mode=LOCAL)
    assert _git(nested_local, "rev-parse", "HEAD") == before
    assert _git(nested_local, "diff", "--cached", "--name-only") == "staged.md"
