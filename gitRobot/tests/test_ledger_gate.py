"""THE HARD CONTRACT: push refuses unless the ledger says the admission set is green.

⚠⚠ THIS FILE EXISTS BECAUSE OF A MEASURED FAILURE. On 2026-08-23 a push of
`55f2d6a` was ALLOWED — 19 blocking checks green, preflight passed, audited,
pushed — while `verdictLedger`'s inventory for that exact hash reported
`0/19 keys, complete: false`. Two systems, opposite answers, and the enforcement
point never asked. Every control here is one half of making that unrepeatable.

The load-bearing distinction throughout: the REGISTRY says what may be RECORDED,
the ADMISSION SET says what must PASS. They are two different facts, not two
copies of one, and conflating them forces a correct implementation to block every
push until every registered type has an emitter.
"""

import json

import pytest

from core import ledger as ledger_client
from core.errors import GitRobotError, RefusalError


def _msg(tmp_path, text="m\n"):
    p = tmp_path / "msg.txt"
    p.write_text(text, encoding="utf-8")
    return str(p)


def _commit(robot, repo, tmp_path, name="a.txt"):
    (repo / name).write_text(name, encoding="utf-8")
    robot.stage([name])
    robot.commit(_msg(tmp_path))


# -- ⭐ THE HEADLINE REGRESSION -----------------------------------------------

def test_push_refuses_when_the_inventory_is_incomplete(robot, repo, tmp_path,
                                                       fake_gate, ledger_refuses):
    """⭐ THIS CONTROL FAILING IS THE EXACT EVENT OF 2026-08-23."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    robot.preflight(wait=True)                     # preflight PASSES

    with pytest.raises(RefusalError) as exc:
        robot.push("illustrated", reason="shipping")

    assert "admission set is not satisfied" in str(exc.value)
    # ⚠ It names the RANGE and how much of it is short, not just a hash. "2 of 2
    # commits" and "the tip is short" are different situations with different work.
    assert "2/2 commit(s) in origin/illustrated..illustrated" in str(exc.value)
    # ⚠ And it prints the ROWS, not a count — the remedies differ by an order of
    # magnitude in cost and summarising throws that away.
    assert "MISSING  build, check_prose" in str(exc.value)
    assert "no flag that skips it" in exc.value.alternative
    # and nothing reached the remote
    assert robot.read("log", ["origin/illustrated", "--oneline"])["output"].count("\n") == 0


def test_a_passing_preflight_is_not_enough(robot, repo, tmp_path, fake_gate,
                                           ledger_refuses):
    """⭐ Guards against the enforcement point drifting back to preflight, which is
    where it was when it failed."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    assert robot.preflight(wait=True)["passed"] is True
    with pytest.raises(RefusalError, match="admission set is not satisfied"):
        robot.push("illustrated", reason="shipping")


def test_the_refusal_is_audited_like_any_other(robot, repo, tmp_path, fake_gate,
                                               ledger_refuses):
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    robot.preflight(wait=True)
    with pytest.raises(RefusalError):
        robot.push("illustrated", reason="shipping")
    record = robot.audit.read()[-1]
    assert record["op"] == "push" and record["decision"] == "refused"
    assert "admission set" in record["detail"]


# -- ⭐ AN EMPTY ADMISSION SET REFUSES ----------------------------------------

def test_an_empty_admission_set_refuses_rather_than_warning(robot, repo, tmp_path,
                                                            fake_gate, ledger_empty):
    """⭐⭐ THE SECOND HALF OF THE 2026-08-23 FAILURE, and the subtler half.

    Tim: "It should have been impossible to push without having the preset of
    requirements from verdictLedger created." An EMPTY admission set is that preset
    not existing. The first build of this gate rendered it as ALLOWED with a loud
    capitalised warning — which is fail-OPEN in the costume of fail-closed, because
    a warning nobody is obliged to act on gates nothing at all.
    """
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    with pytest.raises(RefusalError) as exc:
        robot.push("illustrated", reason="shipping")

    assert "NOTHING GATES THIS PUSH" in str(exc.value)
    # ⚠ It must name the way OUT, or the only discoverable fix is to delete the gate.
    assert "config/admission.v1.json" in exc.value.alternative
    assert "build" in exc.value.alternative          # a type available to promote
    remote = robot.read("log", ["origin/illustrated", "--oneline"])["output"]
    assert len(remote.splitlines()) == 1        # still only the initial commit


def test_the_empty_refusal_distinguishes_empty_from_unsatisfied(robot, repo, tmp_path,
                                                                fake_gate, ledger_empty):
    """"Nothing was required" and "requirements failed" have different remedies —
    promote a type vs. fix the code. Reporting one as the other sends the reader to
    the wrong system."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    with pytest.raises(RefusalError) as exc:
        robot.push("illustrated", reason="shipping")
    assert "admission set is not satisfied" not in str(exc.value)


def test_status_names_the_empty_set_as_a_blocker(robot, ledger_empty):
    """⚠ A status that says "clear" over a push that refuses is worse than no status."""
    blockers = robot.status()["would_block_push"]
    assert any("nothing gates a push" in b for b in blockers)


# -- the inventory is consulted at PUSH, over the pushed hash, every time -----

def test_the_question_asked_is_the_pushed_range(robot, repo, tmp_path,
                                                fake_gate, monkeypatch):
    """⭐⭐ THE RANGE, NOT HEAD. A push publishes every commit the remote lacks.
    Measured 2026-08-23: a push logged `scope 1 ref(s) — range 5892cbc..55f2d6a`, 43
    commits, while the gate asked only about HEAD — certifying the content that will
    EXIST while every intermediate commit rode along unexamined.

    ⚠ It also asserts gitRobot passes a RANGE EXPRESSION and not a commit list:
    §12-0-alpha puts resolution on the server, and a client that resolved the commits
    itself would be the second implementation this integration exists to remove."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)

    seen = []

    def spy(rev_range, admission=None, action="push"):
        seen.append((rev_range, action))
        return {"ok": True, "allowed": True, "range": rev_range, "commits_in_range": 1,
                "blocking_count": 0, "tip": robot.git.head(), "admitted": ["build"],
                "admission_state": "SET", "not_gating": [], "config_sha": "p",
                "commits": [], "line": "ALLOWED"}

    monkeypatch.setattr(ledger_client, "can_push", spy)
    robot.push("illustrated", reason="shipping")

    assert len(seen) == 1
    assert seen[0] == ("origin/illustrated..illustrated", "push")


def test_a_branch_with_no_remote_counterpart_publishes_everything(robot, repo,
                                                                  tmp_path, fake_gate,
                                                                  monkeypatch):
    """⚠ `origin/<branch>..<branch>` does not resolve for a new branch, and the
    tempting fallback — "just check HEAD" — is the quiet fail-open: a brand-new
    branch is exactly when the most unexamined history lands at once."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    import subprocess
    subprocess.run(["git", "branch", "fresh"], cwd=str(repo), check=True,
                   capture_output=True)          # exists locally, never pushed

    seen = []

    def spy(rev_range, admission=None, action="push"):
        seen.append(rev_range)
        return {"ok": True, "allowed": True, "range": rev_range, "commits_in_range": 1,
                "blocking_count": 0, "tip": "x", "admitted": ["build"],
                "admission_state": "SET", "not_gating": [], "config_sha": "p",
                "commits": [], "line": "ALLOWED"}

    monkeypatch.setattr(ledger_client, "can_push", spy)
    robot.push("fresh", reason="first push of a new branch")
    assert seen == ["fresh --not --remotes=origin"]


def test_the_hash_specificity_control(robot, repo, tmp_path, fake_gate, monkeypatch):
    """⭐ Satisfy every key for the commit at A, commit again to reach B, assert push
    refuses. Proves the keys bind to the CONTENT, not to the session — and that a
    later commit cannot ride out on an earlier commit's verdicts."""
    fake_gate(0)
    _commit(robot, repo, tmp_path, "a.txt")
    satisfied = {robot.git.head()}

    def only_satisfied(rev_range, admission=None, action="push"):
        import subprocess
        out = subprocess.run(["git", "rev-list", rev_range], cwd=str(repo),
                             capture_output=True, text=True).stdout.split()
        short = [c for c in out if c not in satisfied]
        return {"ok": True, "allowed": not short, "range": rev_range,
                "commits_in_range": len(out), "blocking_count": len(short),
                "tip": out[0] if out else None, "admitted": ["build"],
                "admission_state": "SET", "not_gating": [], "config_sha": "p",
                "commits": [], "missing": ["build"] if short else [],
                "line": "ALLOWED" if not short else "REFUSED  push  short"}

    monkeypatch.setattr(ledger_client, "can_push", only_satisfied)
    robot.push("illustrated", reason="the range is satisfied")

    _commit(robot, repo, tmp_path, "b.txt")           # a commit nothing examined
    with pytest.raises(RefusalError, match="admission set is not satisfied"):
        robot.push("illustrated", reason="the new commit is not")


# -- ⭐ FAIL CLOSED WHEN THE LEDGER IS DOWN, WITH ITS OWN ERROR TYPE ----------

def test_a_down_ledger_refuses_with_its_own_error_type(robot, repo, tmp_path,
                                                       fake_gate, ledger_down):
    """⚠ Distinguishable from a policy refusal, or somebody debugs the wrong thing
    at 2am."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    robot.preflight(wait=True)
    with pytest.raises(ledger_client.LedgerUnreachable) as exc:
        robot.push("illustrated", reason="shipping")
    assert exc.value.error_type == "ledger_unreachable"
    assert robot.read("log", ["origin/illustrated", "--oneline"])["output"].count("\n") == 0


def test_the_real_client_names_the_no_fallback_rule(monkeypatch, real_ledger_call):
    """The wording matters: a caller told only "unreachable" may go looking for a
    way around. Tested against the REAL client on a dead port, not a fixture."""
    monkeypatch.setattr(ledger_client, "URL", "http://127.0.0.1:59999/mcp")
    monkeypatch.setattr(ledger_client, "TIMEOUT", 2.0)
    with pytest.raises(ledger_client.LedgerUnreachable) as exc:
        ledger_client.call("inventory", {"action": "push", "ref": "HEAD"})
    assert "two-route design returning through the back door" in str(exc.value)
    assert exc.value.error_type == "ledger_unreachable"


def test_a_down_ledger_never_falls_back_to_the_exit_code_path(robot, repo, tmp_path,
                                                              fake_gate, ledger_down):
    """⭐ THE NO-FALLBACK CONTROL — the regression most likely to be reintroduced by
    someone "restoring compatibility". A green preflight must not rescue a push."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    assert robot.preflight(wait=True)["passed"] is True   # the old route says yes
    with pytest.raises(ledger_client.LedgerUnreachable):
        robot.push("illustrated", reason="shipping")
    assert robot.read("log", ["origin/illustrated", "--oneline"])["output"].count("\n") == 0


def test_the_stale_intermediates_remedy_asks_heal_plan_as_a_commit(robot, repo, tmp_path,
                                                                   fake_gate, monkeypatch):
    """⛔ THE HEAL CALL MUST ASK THE QUESTION THE LEDGER ASKED.

    Measured 2026-09-13 on ZeroParadox: the tip was complete, 12 intermediates were STALE,
    and `failed` was empty at every one of them. The refusal told the caller to run
    heal_plan(action='push') on those commits. That judges them against the push set, so
    adversary+editorial showed up as `blocked`, and the caller reported ten commits of review
    FAILs as the cause of a refusal they played no part in. Intermediates are judged as
    COMMITS, and the remedy has to say so."""
    fake_gate(0)
    _commit(robot, repo, tmp_path)

    def tip_ok_intermediate_stale(rev_range, admission=None, action="push"):
        return {"ok": True, "allowed": False, "range": rev_range, "commits_in_range": 2,
                "blocking_count": 1, "tip": robot.git.head(), "admitted": ["build"],
                "admission_state": "SET", "not_gating": [], "config_sha": "p",
                "commits": [
                    {"commit": "a" * 40, "is_tip": False, "complete": False,
                     "stale": ["guards"], "failed": []},
                    {"commit": robot.git.head(), "is_tip": True, "complete": True,
                     "stale": [], "failed": []}],
                "stale": ["guards"], "line": "REFUSED  push  1/2 commit(s) short"}

    monkeypatch.setattr(ledger_client, "can_push", tip_ok_intermediate_stale)
    with pytest.raises(RefusalError) as exc:
        robot.push("illustrated", reason="shipping")

    alt = exc.value.alternative
    assert "THE TIP IS COMPLETE AND 1 EARLIER COMMIT(S) ARE STALE" in alt
    assert "heal_plan(action='commit'" in alt
    assert "heal_plan(action='push'" not in alt
    # ⚠ and no hardcoded count that goes stale the moment precommit records one more step
    assert "11/19" not in alt


# -- ⭐ TWO LISTS, NOT TWO COPIES ---------------------------------------------

def test_registering_a_type_does_not_gate_a_push(tmp_path):
    """⭐ THE 20-EXPERIMENTAL-GATES CASE. Registering is free; gating is a
    deliberate promotion."""
    cfg = tmp_path / "admission.v1.json"
    cfg.write_text(json.dumps({"schema": "zp.admission.v1",
                               "default": "NOT_ADMITTING",
                               "admission": {"commit": [], "push": [], "tag": []}}),
                   encoding="utf-8")
    assert ledger_client.admission_for("push", cfg) == []


def test_promotion_binds_immediately(tmp_path):
    cfg = tmp_path / "admission.v1.json"
    cfg.write_text(json.dumps({"schema": "zp.admission.v1",
                               "default": "NOT_ADMITTING",
                               "admission": {"commit": [], "push": ["build"], "tag": []}}),
                   encoding="utf-8")
    assert ledger_client.admission_for("push", cfg) == ["build"]
    assert ledger_client.admission_for("commit", cfg) == []


def test_a_missing_admission_set_refuses_rather_than_assuming_empty(robot, repo,
                                                                    tmp_path, fake_gate,
                                                                    monkeypatch):
    """⚠ An ABSENT list is not an EMPTY one. Treating "nobody said" as "nothing
    required" is the fail-open shape this whole system exists to end."""
    monkeypatch.setenv("GITROBOT_ADMISSION", str(tmp_path / "nope.json"))
    with pytest.raises(GitRobotError, match="admission set not found"):
        ledger_client.admission_for("push")


def test_an_unnamed_action_refuses(tmp_path):
    cfg = tmp_path / "admission.v1.json"
    cfg.write_text(json.dumps({"schema": "zp.admission.v1",
                               "default": "NOT_ADMITTING",
                               "admission": {"commit": []}}), encoding="utf-8")
    with pytest.raises(GitRobotError, match="names no entry for action"):
        ledger_client.admission_for("push", cfg)


# -- the join is recorded, so a moved bar cannot reinterpret a past action ----

def test_an_allowed_push_records_the_inventory_that_authorised_it(robot, repo, tmp_path,
                                                                  fake_gate, ledger_ok):
    fake_gate(0)
    _commit(robot, repo, tmp_path)
    robot.preflight(wait=True)
    robot.push("illustrated", reason="shipping")

    record = robot.audit.read()[-1]
    assert record["decision"] == "allowed"
    assert record["args"]["inventory_ref"] == robot.git.head()
    assert record["args"]["config_sha"] == "policy-sha"


def test_the_nested_repo_is_not_gated_by_the_ledger(robot, nested_local, tmp_path,
                                                    ledger_down):
    """`.claude-local` has no gate pipeline and no verdicts; demanding an inventory
    there would make its push permanently unreachable rather than safe."""
    (nested_local / "notes.md").write_text("x", encoding="utf-8")
    robot.stage(["-A"], repo_mode=".claude-local")
    msg = tmp_path / "m.txt"
    msg.write_text("note\n", encoding="utf-8")
    robot.commit(str(msg), repo_mode=".claude-local")
    out = robot.push("master", reason="back up notes", repo_mode=".claude-local")
    assert out["decision"] == "allowed"


# -- ⚠ `rely` records but no longer admits commit or push ----------------------

def test_rely_is_not_admitted_at_commit_or_push_but_still_gates_a_tag():
    """⚠⚠ MEASURED CIRCULARITY, 2026-08-26. `rely`'s scope is `tools/verify/*` — it
    reviews the verification tooling — and it gated COMMIT. So every fix to that
    tooling staled it while it blocked the commit carrying the fix. The whole
    remediation plan (guards.py, required.v2.json, the checker sweep) edits
    `tools/verify/`, so the loop deadlocked.

    ⚠ AND THE REGISTRY CONTRADICTS THE BRIEF: the registry declares scope
    `tools/verify/*` while `rely.md`'s own pre-flight says "SCOPE IT … Do not run it
    at `full`." That contradiction is real and is a fact about the registry, not a
    missing declaration.

    ⛔⛔ CORRECTED 2026-09-09 -- THE CONTRADICTION IS REAL, THE CONCLUSION IS CONDITIONAL.
    "Can never be SATISFIED" assumes a step must COVER its scope to pass. It does not:
    `coverage.require_complete` is FALSE, so partial coverage satisfies. Measured against
    the live stream and registry:

        rely verdicts        40 FAIL and 6 PASS. It HAS been satisfied, six times.
        rely at `tag`        ADMITTED, and blocking there on verdict FAIL -- not on any
                             inability to be satisfied.
        rely scope           three globs, not one: tools/verify/*, tools/process/*,
                             .github/workflows/*
        require_complete     FALSE

    ⭐ SO THE HONEST FORM IS CONDITIONAL: the registry-versus-brief contradiction WOULD make
    `rely` unsatisfiable IF `coverage.require_complete` were flipped to true. Today it is
    not, and the bare phrase "unsatisfiable by construction" claimed a property of the TYPE
    when it is a property of a CONFIG SWITCH that is currently off.

    ⚠ THIS SENTENCE HAD PROPAGATED TO SIX SITES, quoted between them as authority, and no
    author re-measured it -- which is the descriptor-drift shape exactly: a document
    describing executable behaviour that nobody executed, agreed on by several copies.

    ⚠⚠ IT IS NOT DELETED, AND THIS TEST EXISTS SO IT IS NOT DELETED LATER EITHER.
    `rely` is the only agent that EXECUTES rather than reads, and its measured law is
    that every BEDROCK finding came from executing. Briefed to attack the controls it
    found 6 BLOCKING, all six inside the control written to fix the previous pass —
    including getting `guards.py` to print `13/13 ok` over a completely neutered push
    gate. Removing the only thing that executes because it is inconvenient during a
    sweep is the "treat a block as an obstacle" failure this server exists to resist.

    Tim, 2026-08-26: "I didn't ever want this gone. I just wanted it to be able to
    work… allow them to be committed but not required to push."
    """
    from core import ledger as ledger_client
    assert "rely" not in ledger_client.admission_for("commit")
    assert "rely" not in ledger_client.admission_for("push")
    assert "rely" in ledger_client.admission_for("tag"), (
        "a release mints a permanent DOI — 'can the tooling be relied on' is exactly "
        "the question that matters there, and it is the one gate that answers it")


def test_the_other_review_gates_still_admit_a_push():
    """⚠ THE CONTROL. Narrowing one type must not quietly thin the push bar — the
    admission set is a COMPLETE list, and dropping `rely` from it is a decision about
    `rely` alone."""
    from core import ledger as ledger_client
    push = ledger_client.admission_for("push")
    # `pdf_coupling` was in this list until ruling 137a retired it (2026-11-30); `no_pdf` took its
    # place as the push-time PDF guard.
    for step in ("editorial", "adversary", "claim_review", "no_pdf"):
        assert step in push, f"{step} fell out of the push bar"


# -- ⚠ check_claude_md: promoted for TWO properties, not for its name ----------

def test_check_claude_md_gates_every_action():
    """Promoted 2026-08-26. Not circular the way `rely` was — it reviews CLAUDE.md,
    not the verification tooling — so edit, re-run, commit is an ordinary loop."""
    from core import ledger as ledger_client
    for action in ("commit", "push", "tag"):
        assert "check_claude_md" in ledger_client.admission_for(action), action


def test_promoting_it_does_not_claim_the_cap_is_enforced():
    """⚠⚠ WHAT A GREEN ROW DOES *NOT* SAY, pinned because the argument for promoting
    it was that R-NOTINLIB reached 36 lines against a 12-line cap and nothing noticed.

    Measured at the source: `cap` is a WARN leg, and `check_claude_md.py` says
    "THE VERDICT IS THE BLOCKING LEGS ONLY." So an over-cap entry still records a
    PASS, and promoting this does NOT fix the case that motivated promoting it. There
    are exactly two blocking legs — rooted paths resolve, named checkers exist — plus
    three legs declared PENDING and, in the checker's own words, "NOT checked and NOT
    passing."

    This test does not assert behaviour; it holds the REASON in the suite so nobody
    later reads a green row as coverage of the shape contract.
    """
    import io, json
    from pathlib import Path
    cfg = Path(__file__).resolve().parents[1] / "config" / "admission.v1.json"
    note = json.load(io.open(cfg, encoding="utf-8-sig")).get(
        "_check_claude_md_promoted", "")
    assert "cap` is a WARN leg" in note
    assert "does not fix that case" in note
    assert "NOT checked and NOT passing" in note
