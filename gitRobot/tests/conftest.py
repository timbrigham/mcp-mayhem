"""A real, disposable git repository per test.

Everything here runs against a throwaway tree — never the configured repository.
A test suite for a guard that could damage the thing it guards would be its own
worst defect.
"""

import subprocess
from pathlib import Path

import pytest

from core.engine import GitRobot


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, encoding="utf-8", errors="replace")
    assert proc.returncode == 0, f"git {' '.join(args)} failed: {proc.stderr}"
    return proc.stdout


@pytest.fixture
def repo(tmp_path) -> Path:
    """An initialised repo with one commit, a remote, and a tracked file."""
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "illustrated")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "tracked.txt").write_text("original\n", encoding="utf-8")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "-q", "-m", "initial")

    bare = tmp_path / "remote.git"
    _git(path, "init", "-q", "--bare", str(bare))
    _git(path, "remote", "add", "origin", str(bare))
    _git(path, "push", "-q", "-u", "origin", "illustrated")
    return path


@pytest.fixture
def robot(repo, tmp_path) -> GitRobot:
    return GitRobot(repo, data_path=tmp_path / "git_ops.jsonl", actor="test",
                    scratch=tmp_path / "scratch")


@pytest.fixture
def dirty(repo):
    """Uncommitted work of both kinds — the thing Tier 1 exists to protect."""
    (repo / "tracked.txt").write_text("PRECIOUS EDIT\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("PRECIOUS NEW FILE\n", encoding="utf-8")
    return repo


@pytest.fixture
def fake_gate(repo):
    """Install a stand-in for the project's gate pipeline at the path gitRobot expects.

    Returns a setter: ``fake_gate(0)`` makes it pass, ``fake_gate(1)`` fail. The
    real pipeline is the consumer project's; what is under test here is that
    gitRobot invokes it, honours its exit code, and records the verdict.
    """
    entry = repo / "tools" / "verify" / "hooks.py"
    entry.parent.mkdir(parents=True, exist_ok=True)

    def _set(exit_code: int, message: str = "gate ran"):
        entry.write_text(
            "import sys\n"
            f"print({message!r} + ' phase=' + (sys.argv[1] if len(sys.argv) > 1 else '?'))\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8")
        return entry

    _set(0)
    return _set


@pytest.fixture(autouse=True)
def _no_caller_carried_between_tests():
    """core/callctx: an in-process `cli.main` sets the caller for the rest of the process, so
    every test starts from 'no caller', as a library caller would."""
    from core import callctx
    callctx.SURFACE.set(None)
    callctx.SESSION.set(None)
    callctx.CALL_ID.set(None)


@pytest.fixture(autouse=True)
def _never_a_live_ledger(monkeypatch):
    """⚠ NO TEST MAY REACH THE RUNNING LEDGER ON :8011.

    `status()` consults `inventory` and `push` consults `can_push`, so BOTH are
    stubbed. Patching only one would let the other reach the real server and make the
    suite pass or fail on the state of the actual ZeroParadox repo. The default is
    UNREACHABLE — the fail-closed answer; tests needing a verdict opt in below, and
    their monkeypatch lands after this one and wins.
    """
    from core import ledger as ledger_client

    def refuse(*a, **k):
        raise ledger_client.LedgerUnreachable(
            "no ledger in tests — opt in with the ledger_ok fixture")

    monkeypatch.setattr(ledger_client, "inventory", refuse)
    monkeypatch.setattr(ledger_client, "can_push", refuse)
    # ⚠ AND `owed`, since merge() started asking it 2026-10-03. Every merge test would otherwise
    # price its fixture against the REAL ZeroParadox ledger on :8011.
    monkeypatch.setattr(ledger_client, "owed", refuse)
    # ⛔ AND `call`, the generic route. Measured 2026-12-14 by the first GitHub Actions run:
    # `tag_create` reads `policy` and `requirements` reads the registry through `call`, so two
    # tests passed on this machine ONLY because the real ledger on :8011 answered. On a runner
    # with no ledger both failed. Stubbing three named functions left the fourth door open.
    _REAL["call"] = ledger_client.call
    monkeypatch.setattr(ledger_client, "call", refuse)


def _range_answer(rev_range, *, allowed, commits=1, blocking=0, admission_state="SET",
                  admitted=("build",), line="", **extra):
    """The can_push payload shape, in one place so a change to it breaks once."""
    return {"ok": True, "allowed": allowed, "range": rev_range,
            "commits_in_range": commits, "blocking_count": blocking,
            "tip": extra.pop("tip", "deadbeef"), "admitted": list(admitted),
            "admission_state": admission_state, "not_gating": [],
            "config_sha": "policy-sha", "commits": [], "missing": [], "stale": [],
            "failed": [], "legacy": [], "line": line, **extra}


_REAL = {}


@pytest.fixture
def real_ledger_call(monkeypatch):
    """The REAL `call`, for a test that must exercise the client's own transport (on a dead
    port, never :8011). Restores what `_never_a_live_ledger` stubbed, for this test only."""
    from core import ledger as ledger_client
    monkeypatch.setattr(ledger_client, "call", _REAL["call"])


@pytest.fixture
def ledger_ok(monkeypatch, repo):
    """A ledger that says every commit in the range is green."""
    from core import ledger as ledger_client

    def fake_can_push(rev_range, admission=None, action="push"):
        # ⚠ admission_state SET, not EMPTY — an empty set REFUSES, so a fixture
        # standing for "the ledger is happy" must name a real requirement or every
        # allow-path test would silently exercise the fail-closed branch instead.
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo),
                              capture_output=True, text=True).stdout.strip()
        return _range_answer(rev_range, allowed=True, tip=head,
                             line=f"ALLOWED  push  0/1 commit(s) short  @ {rev_range}")

    def fake_inventory(ref, action, admission=None):
        return {"ok": True, "complete": True, "ref": ref, "action": action,
                "admitted": ["build"], "admission_state": "SET",
                "config_sha": "policy-sha", "required": 1, "satisfied": 1,
                "registered_not_admitting": [], "line": "ALLOWED"}

    monkeypatch.setattr(ledger_client, "can_push", fake_can_push)
    monkeypatch.setattr(ledger_client, "inventory", fake_inventory)
    return fake_can_push


@pytest.fixture
def ledger_refuses(monkeypatch):
    """A ledger reporting the range short — the 2026-08-23 event."""
    from core import ledger as ledger_client

    def fake_can_push(rev_range, admission=None, action="push"):
        return _range_answer(
            rev_range, allowed=False, commits=2, blocking=2,
            missing=["build", "check_prose"],
            line=("REFUSED  push  2/2 commit(s) short\n"
                  "  MISSING  build, check_prose"))

    def fake_inventory(ref, action, admission=None):
        return {"ok": True, "complete": False, "ref": ref, "action": action,
                "admitted": ["build", "check_prose"], "admission_state": "SET",
                "config_sha": "policy-sha", "required": 2, "satisfied": 0,
                "registered_not_admitting": ["check_pov"],
                "line": "REFUSED  push  0/2 admission keys"}

    monkeypatch.setattr(ledger_client, "can_push", fake_can_push)
    monkeypatch.setattr(ledger_client, "inventory", fake_inventory)
    return fake_can_push


@pytest.fixture
def ledger_empty(monkeypatch):
    """The ledger answering fine, with NOTHING promoted to gate the action.

    ⭐ The state the whole system shipped in on 2026-08-23; it must refuse.
    """
    from core import ledger as ledger_client

    def fake_can_push(rev_range, admission=None, action="push"):
        return _range_answer(rev_range, allowed=True, admission_state="EMPTY",
                             admitted=(), not_gating=["build", "check_prose",
                                                      "check_pov"],
                             line=f"push  0 keys  @ {rev_range}")

    def fake_inventory(ref, action, admission=None):
        return {"ok": True, "complete": True, "ref": ref, "action": action,
                "admitted": [], "admission_state": "EMPTY", "config_sha": "policy-sha",
                "required": 0, "satisfied": 0,
                "registered_not_admitting": ["build", "check_prose", "check_pov"],
                "line": f"{action}  0/0 admission keys"}

    monkeypatch.setattr(ledger_client, "can_push", fake_can_push)
    monkeypatch.setattr(ledger_client, "inventory", fake_inventory)
    return fake_can_push


@pytest.fixture
def ledger_down(monkeypatch):
    from core import ledger as ledger_client

    def boom(*a, **k):
        raise ledger_client.LedgerUnreachable("verdictLedger is not answering")

    monkeypatch.setattr(ledger_client, "can_push", boom)
    monkeypatch.setattr(ledger_client, "inventory", boom)
    return boom


def _init(path):
    for args in (["init", "-q", "-b", "master"], ["config", "user.email", "t@t"],
                 ["config", "user.name", "t"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *args], cwd=str(path), check=True, capture_output=True)


@pytest.fixture
def nested_local(repo, tmp_path):
    """`.claude-local` inside the main checkout, with its own remote — the real shape."""
    local = repo / ".claude-local"
    local.mkdir()
    _init(local)
    (local / "notes.md").write_text("private notes\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(local), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=str(local),
                   check=True, capture_output=True)

    bare = tmp_path / "ZeroParadoxLocal.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True,
                   capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=str(local),
                   check=True, capture_output=True)

    # prod ignores it, exactly as the real repo does
    (repo / ".gitignore").write_text(".claude-local/\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore"], cwd=str(repo), check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", "ignore local"], cwd=str(repo),
                   check=True, capture_output=True)
    return local


import tempfile

# Where pytest puts tmp_path trees on this machine: <tempdir>/pytest-of-<user>/...
_PYTEST_TMP_ROOTS = (Path(tempfile.gettempdir()).resolve(),)


def _is_test_leak(directory: Path, test_roots) -> bool:
    """True when a new directory in the shared scratch was left by a TEST, not the live server.

    A git worktree's `.git` is a FILE: `gitdir: <main repo>/.git/worktrees/<name>`. A test's
    worktree belongs to a fixture repo under pytest's temp tree; a live one belongs to the real
    consumer repository. ⚠ Unknown counts as a leak: no `.git`, unreadable, or not a gitdir line."""
    try:
        line = (directory / ".git").read_text(encoding="utf-8").strip()
    except OSError:
        return True
    if not line.startswith("gitdir:"):
        return True
    gitdir = Path(line.split(":", 1)[1].strip())
    try:
        gitdir = gitdir.resolve()
    except OSError:
        return True
    return any(root in gitdir.parents and "pytest-of-" in str(gitdir) for root in test_roots)


@pytest.fixture(autouse=True)
def _no_leak_into_the_shared_scratch():
    """⛔⛔ NO TEST MAY LEAVE A WORKTREE IN THE SHARED PRODUCTION SCRATCH AREA.

    Measured 2026-09-03 by ZeroParadox: **24 leftover directories in
    `%TEMP%/gitrobot-worktrees`, 20 carrying a dangling `.lake` junction** into pytest fixtures
    that were deleted seconds after the run. `worktree list` registered none of them, and
    `prune` cannot help — it drops records whose DIRECTORIES vanished, and this is the mirror
    case: directories whose RECORDS vanished.

    ⚠ Cause: three `GitRobot(...)` constructions in `test_worktree_junction.py` omitted
    `scratch=`, so they fell back to `DEFAULT_SCRATCH`. The fixture above has always passed one;
    a direct construction silently did not, and nothing said so.

    ⚠⚠ WHY IT IS A CONTROL RATHER THAN JUST A FIX. None of those junctions pointed at the real
    `.lake` — which is the only reason Mathlib was never at risk. A fixture whose junction DID
    point at the real one, plus a teardown that failed, is the destroyed-dependency hazard with
    a fresh door. The mistake is one forgotten kwarg, so it must be caught rather than
    remembered.
    """
    from core.engine import DEFAULT_SCRATCH

    def _snapshot():
        try:
            return {p.name for p in Path(DEFAULT_SCRATCH).iterdir()}
        except OSError:
            return set()

    before = _snapshot()
    yield
    # ⛔ THE SHARED SCRATCH IS ALSO WRITTEN BY THE LIVE SERVER. Measured 2026-10-03: two full-suite
    # runs ERRORED in this teardown on an unrelated test, and each overlapped a real consumer
    # `worktree.add` (17:16:09Z, 20:13:16Z) — the guard counted ZeroParadox's live worktree as a
    # leak from this suite. Only a directory whose `.git` points into PYTEST's temp tree is ours;
    # one with no readable `.git` still counts (fail toward noticing).
    leaked = sorted(n for n in _snapshot() - before
                    if _is_test_leak(Path(DEFAULT_SCRATCH) / n, _PYTEST_TMP_ROOTS))
    assert not leaked, (
        f"this test left {len(leaked)} directory(ies) in the SHARED scratch "
        f"{DEFAULT_SCRATCH}: {leaked[:5]}. Pass scratch=tmp_path/'scratch' to GitRobot(...) — "
        f"a leftover there can hold a .lake junction into a deleted fixture.")


@pytest.fixture
def committed_gate(repo, fake_gate):
    """A PASSING gate pipeline, COMMITTED — the minimum for `merge` to be reachable at all.

    ⭐ NEEDED SINCE 2026-09-05, WHEN `merge` BECAME GATED. A merge creates a commit, and it
    used to create one without running anything — the one commit-producing path in this
    server that skipped the check every other commit-producing path enforces. Tests whose
    subject is something ELSE (the arc handshake, the audit row, branch deletion) merge only
    incidentally, and now need a pipeline present to get past the gate.

    ⚠⚠ COMMITTED, NOT MERELY INSTALLED, AND THAT IS THE WHOLE POINT OF THE FIXTURE.
    `fake_gate` leaves `tools/verify/hooks.py` UNTRACKED, and `merge` calls `_require_clean`
    first — so an untracked gate script is dirt and the merge refuses before the gate is ever
    consulted. A test written that way still goes red-to-green and still asserts a refusal,
    while measuring a completely different guard. Same shape as every other defect this week:
    the check and the claim about different objects.
    """
    fake_gate(0)
    _git(repo, "add", "tools")
    _git(repo, "commit", "-q", "-m", "install gate pipeline")
    return repo
