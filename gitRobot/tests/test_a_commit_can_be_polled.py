"""A commit that outlives its caller can be asked after, and cannot be started twice.

Measured 2026-12-23: with the disk saturated, three commits ran past the client's 300 s limit. The
callers got a bare timeout and no run_id, the commits carried on, and a retry would have run a
second pipeline over the same index.
"""
import inspect
import threading
import time
from pathlib import Path

import pytest

from core import engine as engine_mod
from core.errors import RefusalError, UsageError


def _stage(robot, tree, name="c.txt", **kw):
    (Path(tree) / name).write_bytes(name.encode())
    robot.stage([name], **kw)


def _msg(tmp_path):
    m = tmp_path / "m.txt"
    m.write_bytes(b"m\n")
    return str(m)


@pytest.fixture
def held(robot, fake_gate, monkeypatch):
    """The gate blocks until released, and counts how often it was entered."""
    release, calls, real = threading.Event(), [], robot.gates.run

    def slow(phase, **kw):
        calls.append(phase)
        assert release.wait(30), "never released"
        return real(phase, **kw)

    monkeypatch.setattr(robot.gates, "run", slow)
    release.calls = calls
    yield release
    release.set()


def _finished(robot, run_id):
    for _ in range(600):
        st = robot.commit_status(run_id)
        if st["state"] != "running":
            return st
        time.sleep(0.05)
    raise AssertionError("the commit never finished")


def _rows(robot, decision):
    return [r for r in robot.audit.read() if r.get("op") == "commit" and r["decision"] == decision]


def test_a_slow_commit_returns_an_id_and_then_really_commits(robot, repo, tmp_path, held):
    _stage(robot, repo)
    before = robot.git.head()
    out = robot.commit(_msg(tmp_path), wait_seconds=0.2)
    assert out["state"] == "running" and out["decision"] == "started" and "NOT COMMITTED" in out["note"]
    assert robot.git.head() == before
    assert robot.commit_status(out["run_id"])["state"] == "running"
    held.set()
    st = _finished(robot, out["run_id"])
    assert (st["state"], st["decision"]) == ("concluded", "allowed")
    assert st["head"] == robot.git.head() != before


def test_a_commit_that_finishes_in_time_returns_its_ordinary_receipt(robot, repo, tmp_path, fake_gate):
    _stage(robot, repo)
    out = robot.commit(_msg(tmp_path), wait_seconds=60)
    assert out["decision"] == "allowed" and "state" not in out and out["head"] == robot.git.head()


def test_a_gate_refusal_inside_the_wait_still_reaches_the_caller(robot, repo, tmp_path, fake_gate):
    fake_gate(1, "FINDING-X")
    _stage(robot, repo)
    with pytest.raises(RefusalError, match="FINDING-X"):
        robot.commit(_msg(tmp_path), wait_seconds=60)


def test_a_gate_refusal_after_the_wait_is_readable_by_id(robot, repo, tmp_path, fake_gate, held):
    fake_gate(1, "FINDING-X")
    _stage(robot, repo)
    before = robot.git.head()
    rid = robot.commit(_msg(tmp_path), wait_seconds=0.2)["run_id"]
    held.set()
    st = _finished(robot, rid)
    assert (st["state"], st["decision"]) == ("concluded", "refused")
    assert "FINDING-X" in st["output"] and robot.git.head() == before


def test_a_retry_in_the_same_tree_is_refused_and_names_the_live_run(robot, repo, tmp_path, held):
    _stage(robot, repo)
    rid = robot.commit(_msg(tmp_path), wait_seconds=0.2)["run_id"]
    with pytest.raises(RefusalError) as e:
        robot.commit(_msg(tmp_path), wait_seconds=0.2)
    assert rid in str(e.value) and rid in e.value.alternative
    assert held.calls == ["pre-commit"], "the retry ran a second pipeline"
    assert len(_rows(robot, "started")) == 1
    held.set()
    assert _finished(robot, rid)["decision"] == "allowed"
    _stage(robot, repo, "next.txt")                     # and the tree is free again
    assert robot.commit(_msg(tmp_path), wait_seconds=60)["decision"] == "allowed"


def test_another_worktree_is_not_blocked(robot, repo, tmp_path, held):
    _stage(robot, repo)
    rid = robot.commit(_msg(tmp_path), wait_seconds=0.2)["run_id"]
    wt = robot.worktree("add", ref="HEAD")["path"]
    entry = Path(wt) / "tools" / "verify" / "hooks.py"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("raise SystemExit(0)\n", encoding="utf-8")
    _stage(robot, wt, "w.txt", worktree=wt)
    done = robot.commit(_msg(tmp_path), worktree=wt, wait_seconds=60)
    assert done["decision"] == "allowed"
    assert robot.commit_status(done["run_id"])["state"] == "concluded"  # not the one still running
    assert robot.commit_status(rid)["state"] == "running"


def test_status_answers_about_the_run_asked_for_not_the_latest(robot, repo, tmp_path, fake_gate):
    ids = []
    for name in ("one.txt", "two.txt"):
        _stage(robot, repo, name)
        ids.append((robot.commit(_msg(tmp_path))["run_id"], robot.git.head()))
    assert ids[0][0] != ids[1][0]
    for rid, head in ids:
        st = robot.commit_status(rid)
        assert (st["run_id"], st["head"]) == (rid, head)
    with pytest.raises(UsageError, match="no commit run"):
        robot.commit_status("feedfacecafe")


def test_an_unexpected_error_is_kept_for_a_caller_that_is_polling(robot, repo, tmp_path, monkeypatch, fake_gate):
    go = threading.Event()

    def die(phase, **kw):
        go.wait(30)
        raise RuntimeError("disk gone")

    monkeypatch.setattr(robot.gates, "run", die)
    _stage(robot, repo)
    rid = robot.commit(_msg(tmp_path), wait_seconds=0.2)["run_id"]
    go.set()
    st = _finished(robot, rid)
    assert st["state"] == "died" and "disk gone" in st["error"]


def test_the_served_commit_waits_less_than_the_client_does():
    from gitrobot_server import server
    assert 0 < engine_mod.COMMIT_WAIT_SECONDS < 300
    assert "wait_seconds=COMMIT_WAIT_SECONDS" in inspect.getsource(server.commit)
    assert f"up to {engine_mod.COMMIT_WAIT_SECONDS} s" in server.commit.__doc__
