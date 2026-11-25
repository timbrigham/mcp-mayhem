"""V1–V13, each with a probe that must turn the validator RED.

⚠ V14 (deterministic `reason`) IS RETIRED. It existed only to keep an input
to a per-record hash stable; with the key reduced to (step, basis, revision)
the hash is gone and the rule it needed goes with it.

⚠ THE CONTROLS ARE THE DELIVERABLE, NOT THE AFTERTHOUGHT. Every probe here changes
exactly ONE thing about a record that otherwise passes, so a red result can only
mean the rule fired. The neuter control at the bottom proves that: stub the
validator to return ok unconditionally and every probe must go red. Any probe that
stays green was testing a proxy rather than the rule.
"""

import json

import pytest

from conftest import good, set_policy
from core.errors import ValidationFailure
from core.ledger import Ledger


def errs(ledger, record):
    return ledger.validate(record)["errors"]


def rule(ledger, record, tag):
    """Assert the named rule fired, and report what did fire when it did not."""
    found = errs(ledger, record)
    assert any(e.startswith(tag) for e in found), f"{tag} did not fire; got {found}"
    return found


def test_a_good_record_passes(ledger):
    """The baseline. If this ever fails, every probe below is meaningless."""
    assert errs(ledger, good()) == []


# -- V1: a silent fallback to a permissive basis (FRZ-4) ----------------------

def test_v1_basis_resolution_must_be_stated(ledger):
    rule(ledger, good(basis={"kind": "tree", "value": "a" * 40,
                             "resolved_from": None}), "V1")


def test_v1_fallback_is_legal_but_recorded(ledger):
    """FALLBACK is allowed — the point is that it is VISIBLE, not forbidden."""
    assert errs(ledger, good(basis={"kind": "tree", "value": "a" * 40,
                                    "resolved_from": "FALLBACK"})) == []


# -- V2: warrant-satisfied-while-empty, five measured instances ---------------

def test_v2_pass_with_no_subjects(ledger):
    rule(ledger, good(subjects=[]), "V2")


def test_v2_a_fail_may_have_no_subjects(ledger):
    """Only a PASS is forbidden from examining nothing — a FAIL that could not
    even enumerate its inputs is a legitimate thing to report."""
    assert not any(e.startswith("V2") for e in
                   errs(ledger, good(verdict="FAIL", subjects=[], reason="could not enumerate")))


# -- V3: fake unanimity, and the threshold is CONFIG --------------------------

def test_v3_agreement_needs_unanimity(ledger):
    rule(ledger, good(decided={"how": "agreement", "passes": 3, "agreed": 2, "who": None}), "V3")


def test_v3_agreement_needs_enough_passes(ledger):
    rule(ledger, good(decided={"how": "agreement", "passes": 1, "agreed": 1, "who": None}), "V3")


def test_v3_threshold_is_data_not_a_constant(tmp_path, config_dir):
    """⭐ THE CONTROL THAT PROVES CONFIG IS CONFIG: change the number, restart
    nothing, and watch the same record change verdict."""
    rec = good(decided={"how": "agreement", "passes": 2, "agreed": 2, "who": None})

    strict = Ledger(tmp_path / "a.jsonl", policy_path=config_dir / "policy.v1.json",
                    required_path=config_dir / "required.v2.json")
    assert any(e.startswith("V3") for e in strict.validate(rec)["errors"])

    set_policy(config_dir, **{"agreement.min_passes": 2})
    relaxed = Ledger(tmp_path / "b.jsonl", policy_path=config_dir / "policy.v1.json",
                     required_path=config_dir / "required.v2.json")
    assert not any(e.startswith("V3") for e in relaxed.validate(rec)["errors"])


# -- V4: an aggregate claiming a pass over steps that never ran ---------------

def test_v4_inputs_must_already_exist(ledger):
    rule(ledger, good(inputs=["deadbeef"]), "V4")


def test_v4_leaf_steps_have_empty_inputs(ledger):
    """Checks are INDEPENDENT — `inputs` is the seam between stages, not a link
    within one. A leaf step consuming a predecessor would be a design error."""
    assert errs(ledger, good(inputs=[])) == []


# -- V5 / V6 -------------------------------------------------------------------

def test_v5_signature_needs_who(ledger):
    rule(ledger, good(decided={"how": "signature", "passes": 1, "agreed": 1, "who": None},
                      tier="H"), "V5")


@pytest.mark.parametrize("verdict", ["FAIL", "UNDECIDED"])
def test_v6_a_block_needs_a_reason(ledger, verdict):
    rule(ledger, good(verdict=verdict, reason=None), "V6")


# -- V7: a step inventing a field to smuggle state past the schema ------------

def test_v7_unknown_keys_are_rejected_not_ignored(ledger):
    rule(ledger, good(sneaky_override=True), "V7")


# -- V8: 'prose' and 'check_prose' silently becoming two steps ----------------

def test_v8_unregistered_step_cannot_record(ledger):
    """⭐ The pair that closes the hole: you cannot add a check that silently does
    not count, and you cannot register one that silently is not required."""
    rule(ledger, good(step="check_prosee"), "V8")


# -- V9 / V10 ------------------------------------------------------------------

def test_v9_run_id_is_required(ledger):
    rule(ledger, good(run={"id": "", "started": None, "config_sha": None, "env": {}}), "V9")


def test_v10_config_sha_must_name_a_known_config(ledger):
    rule(ledger, good(run={"id": "r", "started": None,
                           "config_sha": "0" * 64, "env": {}}), "V10")


def test_v10_current_policy_is_accepted(ledger):
    """The ledger stamps its own sha when the caller omits it."""
    assert ledger.append(good())["appended"] is True


# -- V11 / V13: branching and endless regrading, scoped to one basis ----------

def test_v11_branching_is_unrepresentable(ledger):
    ledger.append(good())
    ledger.append(good(revision=1, verdict="FAIL", reason="regraded"))
    # a second revision 1 for the same (step, basis) is the branch
    rule(ledger, good(revision=1, verdict="PASS", reason="different regrade"), "V11")


def test_v11_a_revision_needs_its_predecessor_at_this_basis(ledger):
    rule(ledger, good(revision=2, verdict="FAIL", reason="skipped a step"), "V11")


def test_v11_a_chain_never_crosses_bases(ledger):
    """⭐ An accepted FAIL can never be carried forward onto content it was not
    about — STALE enforced in the identity rather than checked afterwards."""
    ledger.append(good())
    ledger.append(good(revision=1, verdict="FAIL", reason="regraded"))
    other = good(basis={"kind": "tree", "value": "c" * 40, "resolved_from": "explicit"},
                 revision=1, verdict="FAIL", reason="carried forward")
    rule(ledger, other, "V11")


def test_v13_depth_cap_and_it_is_config(ledger, tmp_path, config_dir):
    deep = good(revision=6, verdict="FAIL", reason="regraded to death")
    assert any(e.startswith("V13") for e in ledger.validate(deep)["errors"])

    set_policy(config_dir, **{"supersede.max_depth": 9})
    raised = Ledger(tmp_path / "c.jsonl", policy_path=config_dir / "policy.v1.json",
                    required_path=config_dir / "required.v2.json")
    assert not any(e.startswith("V13") for e in raised.validate(deep)["errors"])


# -- V12: "sudo it away by declaring it a false positive" ---------------------

def test_v12_cannot_override_your_own_prior_decision(human_ledger):
    ledger = human_ledger  # writes a human record; see conftest.human_ledger
    base = {"kind": "tree", "value": "a" * 40, "resolved_from": "explicit"}
    subj = [{"git_blob_id": "b" * 40, "path": "docs/x.md"}]
    ledger.sign(step="check_invariants", subjects=subj, who="tim",
                reason="accepted as known debt", basis=base)
    with pytest.raises(ValidationFailure) as exc:
        ledger.override(step="check_invariants", subjects=subj, who="tim",
                        reason="actually a false positive", basis=base)
    assert any(e.startswith("V12") for e in exc.value.violations)


def test_v12_a_different_person_may_override(human_ledger):
    ledger = human_ledger  # writes a human record; see conftest.human_ledger
    base = {"kind": "tree", "value": "a" * 40, "resolved_from": "explicit"}
    subj = [{"git_blob_id": "b" * 40, "path": "docs/x.md"}]
    ledger.sign(step="check_invariants", subjects=subj, who="tim",
                reason="accepted as known debt", basis=base)
    out = ledger.override(step="check_invariants", subjects=subj, who="reviewer-2",
                          reason="the gate was wrong", basis=base)
    assert out["appended"] is True


# -- ⭐ ONE HASH, AND IT IS GIT'S ---------------------------------------------

def test_the_key_is_readable_and_carries_no_second_hash(ledger):
    """The record key is `step@basis#revision` — a composite of things that
    already exist, not a digest over a description of them.

    ⚠ V14 (deterministic `reason`) was RETIRED with the hash it protected. Prose
    is payload now, free to say whatever is most useful to a human.
    """
    out = ledger.append(good(verdict="FAIL", reason="check took 1.4s on host xyz"))
    assert out["appended"] is True
    assert out["id"] == f"check_invariants@{'a' * 40}#0"


@pytest.mark.parametrize("reason", [
    "check took 1.4s", "failed at 2026-08-22T20:58:13Z",
    "worker pid: 4821 died", "wrote /tmp/abc123def/out.txt",
])
def test_a_nondeterministic_reason_is_now_fine(ledger, reason):
    """Every one of these was refused while `reason` fed a digest. The rule was
    solving a problem the hash created."""
    assert errs(ledger, good(verdict="FAIL", reason=reason)) == []


def test_the_only_hash_in_a_record_is_gits(ledger):
    """basis.value is a git object hash and subjects carry git blob hashes. The
    ledger contributes none of its own."""
    ledger.append(good())
    rec = ledger.store.records()[0]
    assert rec["id"] == f"check_invariants@{'a' * 40}#0"
    assert len(rec["id"]) < 64, "an opaque digest would have crept back in"


def test_an_ambiguous_basis_is_refused_rather_than_escaped(ledger):
    """Git permits '#' in a ref name. Refusing costs a rename; escaping would
    reintroduce the encoding contract the digest needed."""
    bad = good(basis={"kind": "ref", "value": "feature#7", "resolved_from": "explicit"})
    assert any("ambiguous" in e for e in errs(ledger, bad))


# -- ⭐ THE NEUTER CONTROL ------------------------------------------------------

def test_neuter_control_every_probe_depends_on_the_rules(ledger, monkeypatch):
    """Stub the rule engine to return nothing and assert every probe above would
    now PASS. Any record that still fails was being caught by something other than
    the rule its test names — i.e. that probe tests a proxy.

    ⚠ This is the control that distinguishes "the check fired" from "the check
    prevented", which is the gap LOCK-1 was about one project over.
    """
    from core import validate as validate_mod

    probes = [
        good(basis={"kind": "tree", "value": "a" * 40, "resolved_from": None}),
        good(subjects=[]),
        good(decided={"how": "agreement", "passes": 1, "agreed": 1, "who": None}),
        good(inputs=["deadbeef"]),
        good(decided={"how": "signature", "passes": 1, "agreed": 1, "who": None}),
        good(verdict="FAIL", reason=None),
        good(step="check_prosee"),
        good(run={"id": "", "started": None, "config_sha": None, "env": {}}),
        good(revision=6, verdict="FAIL", reason="deep"),
        good(evidence=[]),
    ]
    for p in probes:
        assert errs(ledger, p), "a probe was already green before neutering"

    monkeypatch.setattr(validate_mod, "rules", lambda *a, **k: [])
    for p in probes:
        remaining = [e for e in errs(ledger, p) if not e.startswith("V7")]
        # V7 is structural (an unknown key cannot be rule-checked, only rejected),
        # so it survives neutering by design; everything else must go green.
        assert remaining == [], (
            f"probe still red with the rules neutered: {remaining} — it was "
            f"testing a proxy, not the rule")


# -- ⭐ V15: a subject set is everything the verdict DEPENDS ON ---------------

def _switched(config_dir, tmp_path, switches=("tools/verify/prose_baseline.txt",)):
    doc = json.loads((config_dir / "required.v2.json").read_text(encoding="utf-8"))
    # ⚠ `module` carried deliberately: V20 (2026-09-08) refuses a step that declares no
    # producer, and replacing the whole entry would otherwise drop the one the sample sets.
    doc["types"]["check_prose"] = {"family": "mechanical", "switches": list(switches),
                                   "module": "tools/verify/check_prose.py"}
    (config_dir / "required.v2.json").write_text(json.dumps(doc), encoding="utf-8")
    return Ledger(tmp_path / "r.jsonl", policy_path=config_dir / "policy.v1.json",
                  required_path=config_dir / "required.v2.json")


def test_v15_a_record_omitting_its_switch_is_refused(tmp_path, config_dir):
    """⭐⭐ FOUND BY ZEROPARADOX 2026-08-23. `check_pov` recorded 291 subjects and NOT
    `pov_baseline.txt`. Grandfather a new violation into that baseline and the record
    still reads SATISFIED, because every file it names is unchanged. The verdict
    changed; the record could not tell.

    That is the exemption-switch fail-open arriving through the SUBJECT LIST rather
    than through the gate — and it was a hole already, with no optimisation in play.
    It becomes far worse under a skip-if-unchanged hook: the checker never re-runs, so
    the suppression lands unverified.
    """
    led = _switched(config_dir, tmp_path)
    with pytest.raises(ValidationFailure) as exc:
        led.append(good(step="check_prose",
                        evidence=[{"git_blob_id": "c" * 40,
                                   "path": "tools/verify/check_prose.py"}],
                        subjects=[{"git_blob_id": "b" * 40, "path": "docs/x.md"}]))
    assert "V15" in str(exc.value)
    assert "prose_baseline.txt" in str(exc.value)


def test_v15_naming_the_switch_validates(tmp_path, config_dir):
    led = _switched(config_dir, tmp_path)
    # ⚠ EVIDENCE NAMES THIS STEP'S OWN MODULE. The sample registry declares a `module`
    # for every type as of 2026-09-08 (V20 requires one), which activates V16's STRICT
    # form: a mechanical verdict must name the module the registry says implements it.
    # The generic `good()` evidence points at check_invariants and no longer fits here.
    out = led.append(good(
        step="check_prose",
        evidence=[{"git_blob_id": "c" * 40, "path": "tools/verify/check_prose.py"}],
        subjects=[{"git_blob_id": "b" * 40, "path": "docs/x.md"},
                  {"git_blob_id": "c" * 40, "path": "tools/verify/prose_baseline.txt"}]))
    assert out["id"].startswith("check_prose@")


def test_v15_makes_editing_a_baseline_go_STALE(tmp_path, config_dir):
    """⭐ THE POINT OF THE RULE, not just its refusal. With the switch as a subject,
    editing the baseline moves a blob the record NAMES — so the key goes stale and the
    checker re-runs. The dependency becomes mechanical instead of remembered."""
    from core import inventory as inventory_mod
    led = _switched(config_dir, tmp_path)
    led.append(good(
        step="check_prose",
        evidence=[{"git_blob_id": "c" * 40, "path": "tools/verify/check_prose.py"}],
        subjects=[{"git_blob_id": "b" * 40, "path": "docs/x.md"},
                  {"git_blob_id": "c" * 40, "path": "tools/verify/prose_baseline.txt"}]))
    recs = led.store.records()

    before = inventory_mod.build(
        config=led.config, records=recs, action="commit",
        files={"docs/x.md": "b" * 40, "tools/verify/prose_baseline.txt": "c" * 40},
        ref="t", admission=["check_prose"])
    after = inventory_mod.build(          # the baseline is edited, nothing else
        config=led.config, records=recs, action="commit",
        files={"docs/x.md": "b" * 40, "tools/verify/prose_baseline.txt": "d" * 40},
        ref="t", admission=["check_prose"])

    assert next(r for r in before["rows"]
                if r["step"] == "check_prose")["status"] == "SATISFIED"
    assert next(r for r in after["rows"]
                if r["step"] == "check_prose")["status"] == "STALE"
    assert after["complete"] is False


def test_v15_declaring_switches_needs_no_reason(tmp_path, config_dir):
    """⚠ `switches` is NOT a narrowing — it makes a type STRICTER. The
    reason-less-narrowing rule exists to stop silent WEAKENING, and pricing the safe
    direction the same as the dangerous one would just discourage the safe one."""
    led = _switched(config_dir, tmp_path)          # no `reason` anywhere
    reqs = led.config.requirements("commit")
    assert reqs["check_prose"]["required"] is True
    assert reqs["check_prose"]["switches"] == ["tools/verify/prose_baseline.txt"]


# -- ⭐ the REVIEW record shape, pinned so the answer cannot drift -------------

def test_a_single_pass_agent_verdict_cannot_wear_an_agreement_badge(ledger):
    """⭐ THE RULE THAT MAKES `agreement` MEAN SOMETHING. ZeroParadox is building the
    emitter that lets review gates write records instead of `*_cleared.txt`, and asked
    for this shape rather than probing it — because a probe record for `editorial`
    would, if accepted, SATISFY A GATE NO REVIEW RAN."""
    with pytest.raises(ValidationFailure, match="V3"):
        ledger.append(good(step="check_invariants", verdict="PASS",
                           decided={"how": "agreement", "passes": 1, "agreed": 1,
                                    "who": None}))


def test_agreement_requires_unanimity_not_just_a_quorum(ledger):
    with pytest.raises(ValidationFailure, match="agreed == passes"):
        ledger.append(good(step="check_invariants", verdict="PASS",
                           decided={"how": "agreement", "passes": 3, "agreed": 2,
                                    "who": None}))


def test_a_genuine_agreement_round_validates_without_who(ledger):
    """⚠ `who` is enforced by HOW, never by family. For an agreement record the
    accountability is `passes >= 3` plus `run.id`; forcing `who` would produce
    placeholder attribution, which is worse than an honest absence."""
    out = ledger.append(good(step="check_invariants", verdict="PASS",
                             decided={"how": "agreement", "passes": 3, "agreed": 3,
                                      "who": None}))
    assert out["id"]


def test_a_review_family_step_may_legitimately_record_mechanically(ledger):
    """⭐ WHY FAMILY CANNOT BE THE TRIGGER FOR REQUIRING `who`. `claim_review` is
    review-family, and its PASS — "no baseline entry was removed" — genuinely IS a
    computation. A rule keyed on family would refuse the one review-family record that
    already works, and would have been added on the way to answering a question about
    the four that do not exist yet."""
    assert ledger.config.requirements("push")["claim_review"]["family"] == "review"
    out = ledger.append(good(step="claim_review", tier="H", verdict="PASS",
                             evidence=[{"git_blob_id": "c" * 40,
                                        "path": ".claude/commands/claim-review.md"}],
                             decided={"how": "mechanical", "passes": 1, "agreed": 1,
                                      "who": None}))
    assert out["id"].startswith("claim_review@")


def test_min_passes_gates_only_agreement_so_a_signature_can_satisfy(human_ledger):
    """⭐ THE ANSWER TO REQ-22(b), pinned because it decides how four gate briefs get
    written and could not be determined by trying it — the experiment IS a forged
    review on a registered step.

    `min_passes` is 3 and V3 requires `agreed == passes >= min_passes`, but V3 only
    fires on `how: "agreement"`. A `signature` record never reaches it, so a
    single-pass review CAN satisfy a gate — with a signatory, and only that way.
    """
    ledger = human_ledger  # writes a human record; see conftest.human_ledger
    from core import inventory as inventory_mod
    rec = {"schema": "zp.record.v1", "step": "editorial", "tier": "H",
           "verdict": "PASS", "revision": 0, "inputs": [], "run": {"id": "r"},
           "basis": {"kind": "tree", "value": "a" * 40, "resolved_from": "explicit"},
           "subjects": [{"path": "docs/x.md", "git_blob_id": "b" * 40}],
           "decided": {"how": "signature", "passes": 1, "agreed": 1, "who": "tim"}}
    ledger.append(rec)
    inv = inventory_mod.build(config=ledger.config, records=ledger.store.records(),
                              action="push", files={"docs/x.md": "b" * 40},
                              ref="a" * 40, admission=["editorial"])
    assert next(r for r in inv["rows"]
                if r["step"] == "editorial")["status"] == "SATISFIED"
    assert inv["complete"] is True


def test_a_signature_still_cannot_be_anonymous(human_ledger):
    """⚠ THE HALF THAT KEEPS THE ABOVE FROM BEING A HOLE. If a single-pass review may
    satisfy a gate through `signature`, then `who` is the entire accountability — and
    V5 is what stops it becoming a `*_cleared.txt` with extra steps."""
    ledger = human_ledger  # writes a human record; see conftest.human_ledger
    with pytest.raises(ValidationFailure, match="V5"):
        ledger.append(good(step="check_invariants", verdict="PASS",
                           decided={"how": "signature", "passes": 1, "agreed": 1,
                                    "who": None}))


# -- ⭐⭐ AN AGREEMENT ROUND IS ONE RECORD, NEVER A REVISION CHAIN -------------

def test_three_concurring_passes_are_one_record_carrying_passes(ledger):
    """⭐⭐ THE ANSWER TO ZeroParadox's Q3, pinned because it was asked as a choice
    between two shapes and only one of them is representable.

    `min_passes: 3` and `(step, basis, revision)` unique looked like a contradiction:
    three passes over one basis, and V11 refusing the second and third. It is not a
    contradiction — it is V11 correctly refusing a MISREADING. `passes`/`agreed` are
    fields on ONE record precisely so a panel needs one key.
    """
    out = ledger.append(good(step="editorial", tier="A", verdict="PASS",
                             decided={"how": "agreement", "passes": 3, "agreed": 3,
                                      "who": None}))
    assert out["appended"] is True


def test_a_revision_per_pass_is_refused_and_would_have_lied(ledger):
    """⚠⚠ THE OTHER SHAPE, AND WHY IT IS WORSE THAN MERELY REFUSED. `revision` is an
    ordinal of SUPERSESSION, not a counter of attempts: revision 1 says "this regrades
    revision 0". Three concurring passes written as revisions 0,1,2 therefore claim
    that two of the three were OVERRULED, and the tip — a single pass's verdict —
    inherits the chain's authority. V13 would then cap the panel at
    `supersede.max_depth` and tell an operator that "the step or the subject needs
    fixing", about a round that agreed with itself.

    The chain is refused for a different reason first (V11: no revision 0 to
    supersede, since a chain never crosses bases), which is the rule doing its job at
    the earliest point.
    """
    ledger.append(good(step="editorial", tier="A", verdict="PASS",
                       decided={"how": "agreement", "passes": 3, "agreed": 3,
                                "who": None}))
    with pytest.raises(ValidationFailure, match="V11"):
        ledger.append(good(step="editorial", tier="A", verdict="PASS", revision=1,
                           basis={"kind": "tree", "value": "z" * 40,
                                  "resolved_from": "explicit"},
                           decided={"how": "agreement", "passes": 3, "agreed": 3,
                                    "who": None}))


def test_a_split_panel_is_expressible_and_three_records_could_not_be(ledger):
    """⭐ THE POSITIVE CASE FOR THE ONE-RECORD SHAPE. Two of three agreeing is a real
    outcome, and the fields say so exactly — `passes: 3, agreed: 2` with V3 refusing
    the PASS. Three separate records would have to represent that as two PASSes and a
    FAIL at one key, which is branching: two defensible answers, neither operative."""
    split = good(step="editorial", tier="A", verdict="PASS",
                 decided={"how": "agreement", "passes": 3, "agreed": 2, "who": None})
    assert any(e.startswith("V3") for e in errs(ledger, split))
    honest = dict(split, verdict="UNDECIDED",
                  reason="panel split 2/3; no unanimity, so no pass")
    assert errs(ledger, honest) == []


# -- ⭐ the rename: run.policy_sha -> run.config_sha (2026-08-25) --------------

def test_the_old_key_is_refused_by_name_not_silently_ignored(ledger):
    """⭐⭐ THE FAIL-QUIET THIS RENAME NEARLY SHIPPED WITH. `_prepare` stamps
    `config_sha` when it is blank — so a caller still sending a REAL value under
    `run.policy_sha` would have had it silently ignored and overwritten with the
    current sha. That caller believes it has PINNED the bar its verdict is judged
    against. Honouring neither the value nor the intent, without saying so, leaves its
    next question — "why does my record name a different config?" — with no findable
    answer.

    ⚠ The message must name the RENAME. "run.config_sha is required" would send
    someone looking for a field they are certain they already set.
    """
    rec = good(run={"id": "r", "started": None, "policy_sha": "0" * 64, "env": {}})
    found = [e for e in errs(ledger, rec) if e.startswith("V10")]
    assert found, f"V10 did not fire; got {errs(ledger, rec)}"
    assert "RENAMED" in found[0] and "run.config_sha" in found[0]


def test_a_null_old_key_is_the_ordinary_client_and_is_ignored(ledger):
    """⚠⚠ THE CONTROL, and without it the rename is an outage. Every pre-rename client
    sends `"policy_sha": None` and lets the server fill it in — including the one
    installed in ZeroParadox right now. It pinned nothing, so nothing is being
    overridden, and it must keep working untouched."""
    rec = good(run={"id": "r", "started": None, "policy_sha": None, "env": {}})
    assert errs(ledger, rec) == []


def test_history_written_under_the_old_key_stays_known(ledger):
    """⚠ 235 records carry `run.policy_sha` and are NEVER rewritten — the stream is
    append-only, and editing history to tidy a field name is the one operation this
    design exists to make impossible. So the known-set reads both keys; V10 asks a
    set-membership question, and for that question the two carry the same fact."""
    ledger.store.append(dict(good(), id="legacy@old#0",
                             run={"id": "r", "started": None,
                                  "policy_sha": "1" * 64, "env": {}}))
    assert "1" * 64 in ledger.store.config_shas()


# -- ⚠ V9's refusal must name how to satisfy it -------------------------------

def test_v9_names_how_to_supply_the_run_id(ledger):
    """⚠⚠ MEASURED COST OF A REFUSAL THAT NAMED NO ALTERNATIVE, 2026-08-26. The old
    message said run.id "comes from the pipeline (ZPLEDGER_RUN), not the caller's
    imagination". ZeroParadox ran seven stale checkers by hand, was refused on every
    one, and concluded the only way to refresh those keys was to let `hooks.py` run
    them — a whole preflight cycle to do what one exported variable does.

    It is FALSE that a caller cannot supply it: `record.emit` reads
    `os.environ["ZPLEDGER_RUN"]`, so a hand-run sets it exactly the way the pipeline
    does. §3's rule holds for a validation refusal as much as a git one — a refusal
    that does not name the alternative is how a workaround gets invented, and here it
    invented a costly one."""
    found = [e for e in errs(ledger, good(
        run={"id": "", "started": None, "config_sha": None, "env": {}}))
        if e.startswith("V9")]
    assert found
    assert "ZPLEDGER_RUN=" in found[0], "the refusal must name the alternative"


def test_v9_does_not_name_a_cli_flag_this_server_cannot_see(ledger):
    """⛔⛔ THIS ASSERTION USED TO READ `assert "--run" in found[0]` — the control PINNED
    the defect in place. Measured 2026-09-09: `check_claude_md.py` accepts
    [-h] [--measure] [--selftest] [--record] and has no `--run` at all, so V9 handed a
    refused consumer two remedies of which one did not exist for the checker in their
    hand. They reported the `ZPLEDGER_RUN` half worked first try.

    ⚠ IT IS THE 2026-08-26 DEFECT WITH THE SIGN FLIPPED, IN THE SAME SENTENCE. That one
    denied a route that worked; this one offered a route that does not. Both are this
    server making a claim about a caller it cannot observe. `ZPLEDGER_RUN` is the one
    route a refusal written on this side can promise, because `record.emit` and
    `Ledger.append` both read it in this repo.

    ⚠ AND A SECOND MAYBE-ROUTE IS NOT FREE. A refusal exists to end a guess; naming an
    interface the server cannot verify puts the guess back, and the reader who follows
    the wrong half spends the debugging session the message was written to prevent."""
    found = [e for e in errs(ledger, good(
        run={"id": "", "started": None, "config_sha": None, "env": {}}))
        if e.startswith("V9")][0]
    assert "--run" not in found, (
        "V9 must not name a CLI flag; this server cannot see any caller's argparse")


def test_v9_does_not_claim_to_authenticate_the_run(ledger):
    """⚠ The old wording claimed the value came FROM the pipeline, which nothing
    verifies — the same overclaim V16 is careful not to make. Attribution, not
    authentication, and the message says so rather than implying otherwise."""
    found = [e for e in errs(ledger, good(
        run={"id": "", "started": None, "config_sha": None, "env": {}}))
        if e.startswith("V9")][0]
    assert "ATTRIBUTION, not authentication" in found
    assert "caller's imagination" not in found


def test_v2_names_the_empty_index_as_the_likely_cause(ledger):
    """⚠⚠ MEASURED 2026-08-29, AND IT COST THE ZP SESSION A DEBUGGING DETOUR. With
    an empty index, `ledger_subjects` correctly fences every edited path, the subject
    list arrives empty, and three checkers reported `exit 1` / `exit 2 — ran, but its
    verdict was NOT RECORDED`. That reads as three broken checkers. All five passed
    the moment anything was staged — same command, same bytes, only the index changed.

    The old message said only that a step cannot pass having examined nothing: true,
    and it points at the CHECKER. This is the THIRD of my refusals to send them
    somewhere else (V9 cost a preflight cycle; V11 sent them to supersede when staging
    was the answer), and all three were written from the RULE's point of view rather
    than the caller's."""
    found = [e for e in errs(ledger, good(subjects=[])) if e.startswith("V2")]
    assert found
    assert "NOTHING IS STAGED" in found[0]
    assert "stage the paths you edited" in found[0]
    assert "The checker is fine" in found[0]


def test_v2_still_names_the_defect_it_was_written_for(ledger):
    """⚠ THE CONTROL. Adding the common cause must not bury the rule: an empty subject
    set on a PASS is warrant-satisfied-while-empty, five measured instances, and the
    message must still say so for the case where the step really did examine
    nothing."""
    found = [e for e in errs(ledger, good(subjects=[])) if e.startswith("V2")][0]
    assert "cannot pass having examined nothing" in found
    assert "the defect this rule exists to catch" in found


# -- V16b: a scoped mechanical UNDECIDED must name its own checker ------------


def _undecided(**over):
    """A mechanical UNDECIDED built from the house fixture, so a probe changes one thing."""
    rec = good(verdict="UNDECIDED",
               decided={"how": "mechanical", "passes": 1, "agreed": 1, "who": None},
               evidence=[])
    rec.update(over)
    return rec


def test_v16b_a_scoped_mechanical_undecided_must_name_its_checker(ledger):
    """⭐⭐ THE ESCALATION CANNOT HAND OVER CODE THE RECORD DOES NOT NAME.

    A mechanical step that reaches its limit records UNDECIDED, and something hands the failing
    bytes to an agent round that supersedes at a higher revision. That handoff needs the CHECKER
    THAT GAVE UP at the exact version — `evidence` carries [{path, git_blob_id}], so it is
    reconstructable from git rather than described in prose.
    """
    subject = good()["subjects"][0]["path"]
    rule(ledger, _undecided(failing=[subject]), "V16b")


def test_v16b_does_not_stop_a_dying_checker_recording_that_it_died(ledger):
    """⛔ THE CASE A BLANKET VERSION OF THIS RULE WOULD HAVE BROKEN.

    V16's own comment already ruled it out: "requiring evidence there would also stop a checker
    that DIED before it could hash itself from recording the fact that it died." So `failing` is
    the discriminator — **if you were specific enough to name which files defeated you, you were
    alive enough to name yourself.** An UNDECIDED with no `failing` indicts every subject, is
    fail-closed, and stays recordable with no evidence at all.
    """
    assert not any(e.startswith("V16b") for e in errs(ledger, _undecided())),         "a checker that died must still be able to record that it died"


# -- V16c: which VERSION of the tool, not merely which file -------------------


def _pin(config_dir, step, module, approved):
    """Add `approved_modules` to a step in the REGISTRY (required.v2.json), not the policy."""
    path = config_dir / "required.v2.json"
    doc = json.loads(path.read_text(encoding="utf-8"))
    types = doc.get("types") if isinstance(doc.get("types"), dict) else doc
    types.setdefault(step, {})
    types[step]["module"] = module
    types[step]["approved_modules"] = approved
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def test_v16c_refuses_an_unapproved_build_of_an_approved_module(tmp_path, config_dir):
    """⭐⭐ A PATH SAYS WHICH TOOL RAN; A BLOB SAYS WHICH VERSION, AND ONLY THE SECOND IS
    REVIEWABLE.

    V16 pins a step to a module path, so its verdicts must name that file. That accepts an
    EDITED checker exactly as readily as a reviewed one. `approved_modules` pins the build.

    ⚠ Tim, 2026-09-06, on the two-step cost (edit the tool, then approve its hash): *"the
    'silently can't record' is the problem. fail loudly."* So the refusal names the offending
    blob AND the remedy — the next attempt is on different bytes, so naming what failed is
    useless without naming what to approve.
    """
    rec = good()
    step = rec["step"]
    module = f"tools/verify/{step}.py"
    rec["evidence"] = [{"path": module, "git_blob_id": "d" * 40}]
    _pin(config_dir, step, module, ["a" * 40, "b" * 40])
    # ⚠ Build the ledger AFTER pinning: Config is read in Ledger.__init__, so a fixture-built
    # ledger has already loaded the registry and would never see the edit.
    ledger = Ledger(tmp_path / "records.jsonl",
                    policy_path=config_dir / "policy.v1.json",
                    required_path=config_dir / "required.v2.json")

    found = errs(ledger, rec)
    assert any(e.startswith("V16c") for e in found), f"V16c did not fire; got {found}"
    msg = next(e for e in found if e.startswith("V16c"))
    assert "d" * 40 in msg, "the refusal must name the blob that was rejected"
    assert "approved_modules" in msg, "the refusal must name the remedy, not just the fault"


def test_v16c_accepts_an_approved_build(tmp_path, config_dir):
    """The other direction: a pinned step records normally when the build is on the list."""
    rec = good()
    step = rec["step"]
    module = f"tools/verify/{step}.py"
    rec["evidence"] = [{"path": module, "git_blob_id": "a" * 40}]
    _pin(config_dir, step, module, ["a" * 40, "b" * 40])
    ledger = Ledger(tmp_path / "records.jsonl",
                    policy_path=config_dir / "policy.v1.json",
                    required_path=config_dir / "required.v2.json")
    assert not any(e.startswith("V16c") for e in errs(ledger, rec))


def test_v16c_is_silent_when_the_registry_pins_nothing(ledger):
    """⛔ AN ABSENT PIN IS DISCLOSED, NEVER SILENTLY REFUSED — and never silently permitted.

    Refusing every unpinned step would brick all twenty mechanical steps the moment this
    shipped: an outage, not a loud failure. So an unpinned step records, and
    `Config.unpinned_modules` names it on every `policy()` call so nobody has to read source
    to find out which tools are unconstrained.
    """
    assert not any(e.startswith("V16c") for e in errs(ledger, good())),         "a step with no approved_modules must still record"


# -- V19: a FAIL must name what it indicts ------------------------------------


def test_v19_refuses_a_fail_that_names_nothing(ledger):
    """⭐⭐ ABSENCE CARRYING A MAXIMAL CLAIM. An absent `failing` is read by the resolver as
    INDICTING EVERY SUBJECT — so a FAIL that says nothing says *everything*, by omission.

    Measured harm: `check_checkers` examined 24 files, failed on one, and condemned all 24,
    with the narrow set sitting in a local variable (`LED-10a`). Worst-verdict-wins then read
    FAIL for every commit sharing those 23 innocent blobs, including one that predated the bad
    file existing at all.

    ⚠ Tim, 2026-09-07: *"absence should render as unknown, not pass."* The same argument
    refuses absence rendering as EVERYTHING.
    """
    assert rule(ledger, good(verdict="FAIL", reason="x", failing=[]), "V19")
    assert rule(ledger, good(verdict="FAIL", reason="x", failing=None), "V19")


def test_v19_accepts_a_fail_that_names_its_subset(ledger):
    """⚠ THE MUST-SUPPRESS HALF. A rule that refuses everything is not a rule."""
    assert not any(e.startswith("V19") for e in
                   errs(ledger, good(verdict="FAIL", reason="x",
                                     failing=["docs/x.md"])))


def test_v19_does_not_touch_undecided_so_a_dying_checker_still_records(ledger):
    """⛔⛔ THE CASE THAT REFUTED THE FIRST DRAFT, PINNED SO IT CANNOT COME BACK.

    V19 was written for FAIL **and** UNDECIDED. `test_v16b_does_not_stop_a_dying_checker_
    recording_that_it_died` went red, and the design it defends is right: *"if you were
    specific enough to name which files defeated you, you were alive enough to name
    yourself."*

    ⚠⚠ A checker that CRASHED cannot name a subset. Requiring one stops it recording that it
    died, and the step renders MISSING rather than UNDECIDED — **absence rendering as NOTHING
    instead of as unknown**, which is strictly worse and the opposite of the rule's purpose.

    ⭐ The line is CAPABILITY, not safety direction. Both a wide FAIL and a wide UNDECIDED are
    fail-closed. The difference is that a FAIL always COULD have named its subset and withheld
    it; a dead checker could not.
    """
    assert not any(e.startswith("V19") for e in
                   errs(ledger, good(verdict="UNDECIDED", reason="could not enumerate",
                                     failing=[], evidence=[])))


def test_v19_is_governed_by_the_rule_engine_not_the_shape_pass(ledger):
    """⚠ IT WAS FIRST WRITTEN IN `structural()`, AND THE NEUTER CONTROL CAUGHT IT.

    `test_neuter_control_every_probe_depends_on_the_rules` stubs the rule engine and asserts
    every probe goes green. V19 stayed RED — because `structural()` is the shape pass and runs
    regardless. **A probe that survives the rules being switched off is testing a proxy.**

    V19 is policy about what a blocking verdict must CARRY, not about whether the record can be
    READ, so it belongs with V1-V18. This asserts where it lives, by behaviour rather than by
    reading the source.
    """
    from core import validate as validate_mod
    assert not any(e.startswith("V19") for e in
                   validate_mod.structural(good(verdict="FAIL", reason="x", failing=[]))), (
        "V19 must not fire from the shape pass — it is a rule, and the neuter control "
        "only governs `rules()`")


# -- coverage_gap must not advise against the one thing that would work ---------

def test_a_stale_fail_does_not_produce_fix_the_findings_advice():
    """⛔⛔ MEASURED 2026-09-09, REPORTED BY THE CONSUMER. The old condition was `any FAIL
    for this step anywhere in the stream`, with no test that it concerned the bytes in
    hand. A step whose row status was LEGACY_IDENTITY — `build`, 524 applies, 0 have,
    gating a tag — was told "fix the findings, so re-running changes nothing", while
    `inventory` said of the same step at the same ref "re-record it". Two tools, opposite
    instructions, and the wrong one told the caller NOT to do the thing that clears it.

    ⚠ A FAIL indicts BYTES. If every subject it names has moved, it is not why this step
    has no PASS today. Same error as taking records[-1] for the deciding record."""
    from core.inventory import _gap_remedy
    files = {"a.py": "b" * 40}                      # the tree today
    stale_fail = [{"step": "s", "verdict": "FAIL",
                   "subjects": [{"path": "a.py", "git_blob_id": "a" * 40}]}]   # older bytes
    assert _gap_remedy("s", 1, ["a.py"], stale_fail, files) == (
        "run the step over the listed paths and record")


def test_a_live_fail_still_produces_fix_the_findings_advice():
    """⚠ THE OTHER LEG, AND IT MUST NOT REGRESS. Measured 2026-08-25: `editorial`,
    `adversary` and `rely` cover their whole scope and pass NONE of it, and for those
    re-running genuinely changes nothing — the remedy is to fix findings. Narrowing the
    condition must not cost that."""
    from core.inventory import _gap_remedy
    files = {"a.py": "a" * 40}
    live_fail = [{"step": "s", "verdict": "FAIL",
                  "subjects": [{"path": "a.py", "git_blob_id": "a" * 40}]}]
    assert "re-running changes nothing" in _gap_remedy("s", 1, ["a.py"], live_fail, files)


def test_a_partial_gap_never_says_re_running_changes_nothing():
    """The claim is about a step that passes NONE of its scope. With something passing,
    re-running demonstrably does change things."""
    from core.inventory import _gap_remedy
    files = {"a.py": "a" * 40}
    live_fail = [{"step": "s", "verdict": "FAIL",
                  "subjects": [{"path": "a.py", "git_blob_id": "a" * 40}]}]
    assert _gap_remedy("s", 5, ["a.py"], live_fail, files) == (
        "run the step over the listed paths and record")
