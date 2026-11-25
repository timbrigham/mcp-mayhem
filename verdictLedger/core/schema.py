"""The record shape and its primary key.

⚠⚠ THERE IS EXACTLY ONE HASH IN THIS SYSTEM AND IT IS GIT'S (Tim, 2026-08-23).

The first draft content-addressed each record with a sha256 over its own fields.
That was inherited from the spec and kept unexamined, and it was wrong twice over:

  * **It was redundant.** `basis.value` already carries a git object hash — a tree
    sha at commit time, a commit sha at push time. Git has already content-
    addressed the thing being judged. A second hash over a description of that
    content adds no identity that the first one did not.
  * **It manufactured its own problems.** Hashing fields required pinning a
    canonical JSON encoding (key order, separators, `ensure_ascii`) because a
    reimplementation had to reproduce the digest to re-verify a deposit. And
    because free prose was in the digest, it required a rule forbidding
    nondeterministic `reason` text — a validation rule invented to protect a hash
    that need not have existed.

**The key is composite and readable:** `step@basis#revision`. It follows directly
from V11 — `(step, basis, revision)` is unique in the stream — so that triple IS
the primary key and everything else is payload determined by it. A stranger
re-verifying a deposit in ten years reads the fields; there is no encoding
contract to honour and nothing to recompute.
"""

from __future__ import annotations

import json
from typing import Any

SCHEMA_ID = "zp.record.v1"

TIERS = ("M", "A", "H")
VERDICTS = ("PASS", "FAIL", "UNDECIDED")
BASIS_KINDS = ("range", "ref", "scope", "subjects", "tree")


def subjects_tree(subjects) -> "str | None":
    """⭐ The `subjects` basis value: the GIT TREE ID of exactly the bytes a record names.

    Tim, 2026-11-22: *"we need to be able to do overrides on a specific set of bytes without having
    to iterate to a new blob ID as well.. Maybe not four every function but the signatures on my
    part in particular"*. What forced it: a signature over 145 unchanged files was refused by V11,
    because rev 0 at the index tree's basis was already held by an unrelated two-file agent review.
    Revision 1 would have superseded that review, and only re-keying to the commit id got through,
    which worked by accident. He chose (AskUserQuestion, same day) a basis whose value IS the byte
    set, for tier-H signatures only, with V11 left exactly as it is.

    ⚠⚠ IT IS GIT'S HASH, NOT A NEW ONE, ON PURPOSE. This module's first paragraph is Tim's
    2026-08-23 rule that there is exactly one hash in this system and it is git's. A sha256 over
    the pairs would have been the second hash that rule retired. This is the tree `git write-tree`
    produces for an index holding these blobs at these paths, every entry mode 100644, so anyone
    can recompute it with git and nothing else. (Mode is fixed because subjects carry no mode: the
    claim is about the bytes, not the executable bit.)

    None when the set cannot name a tree: empty, a subject without a 40-hex blob, a repeated path,
    or a path that is both a file and a directory. A None never matches a value, so it refuses.
    """
    import hashlib
    import re
    root: dict = {}
    if not isinstance(subjects, list) or not subjects:
        return None
    for s in subjects:
        path, blob = (s or {}).get("path"), (s or {}).get("git_blob_id")
        if not (isinstance(path, str) and path and isinstance(blob, str)
                and re.fullmatch(r"[0-9a-f]{40}", blob)):
            return None
        parts = path.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return None
        node = root
        for p in parts[:-1]:
            node = node.setdefault(p, {})
            if not isinstance(node, dict):
                return None
        if parts[-1] in node:
            return None
        node[parts[-1]] = blob

    def _tree(node: dict) -> bytes:
        # git sorts tree entries by name, with a directory compared as if it ended in '/'.
        body = b""
        for name in sorted(node, key=lambda n: n + "/" if isinstance(node[n], dict) else n):
            val = node[name]
            if isinstance(val, dict):
                body += b"40000 " + name.encode() + b"\0" + _tree(val)
            else:
                body += b"100644 " + name.encode() + b"\0" + bytes.fromhex(val)
        return hashlib.sha1(b"tree %d\0" % len(body) + body).digest()

    return _tree(root).hex()
RESOLVED_FROM = ("explicit", "upstream", "FALLBACK")
# ⚠⚠ HOW A VERDICT WAS REACHED — and for a REVIEW-family step this field is the whole
# difference between a record that means a review happened and one that means nothing.
# Written here rather than in a thread because ZeroParadox asked (REQ-21) and correctly
# refused to determine it by experiment: emitting a probe `editorial` record to see
# whether the shape is accepted would, if accepted, SATISFY A GATE NO REVIEW RAN.
#
#   mechanical   a computation. Right for checkers. Also right for `claim_review`,
#                whose PASS ("no baseline entry was removed") genuinely is computed —
#                which is why FAMILY cannot be what decides this field.
#   agreement    an agent round that actually executed. V3: a PASS requires
#                `agreed == passes` and `passes >= policy.agreement.min_passes` (3),
#                so a single-pass LLM verdict cannot wear an agreement badge.
#   signature    a human accepting without the round being run. V5 requires a non-null
#                `who`: an anonymous human pass is the *_cleared.txt hole with extra
#                steps. This is the sanctioned cheap route while emitters are landing —
#                a human accepting a key is attributable; a key that never had to exist
#                is not.
#   override     a REGRADE: "the gate erred", the opposite signal to `signature`, which
#                is an ACCEPT of a standing FAIL as carried debt. V12 requires `who` and
#                forbids overriding your own prior decision.
#
# ⚠⚠ `min_passes` GATES ONLY `agreement`. Measured 2026-08-23: a `signature` record
# with `passes: 1` appends and reads SATISFIED, because V3 never fires on it. So a
# single-pass review CAN satisfy a gate — via `signature`, and only with a signatory.
#
# THE TRAP THAT FOLLOWS, and it is still a trap: the review gates each run ONE agent,
# so `agreement` refuses them (V3 wants 3 unanimous). The tempting fix is to record
# `signature` with the AGENT as `who`. Do not, and this is now enforced by V17 rather
# than asked for: `signature` means a HUMAN accepted a verdict the round did not
# produce, and putting an agent's name there claims an accountability that does not
# exist. Measured 2026-08-25: the server ACCEPTED `signature` with `who:
# "adversary-agent"` -- LED-6's shape one field over, and it was the only route to a
# review PASS that worked, so it was the one an agent under pressure would take.
#
# ⭐ THE ROUTE FOR A DELEGATED AGENT IS `delegated`, which is honest about being one
# round and names the brief it ran under.
#
# The honest shapes for a single agent round are: the agent produces findings and a
# PERSON signs (who = the person, which is what Tim's cheap route is for), or the gate
# genuinely runs three independent passes and records `agreement`. Adding a fifth enum
# value for "one agent judged it" would re-open precisely what V3 exists to close —
# single-pass AI verdicts wearing a consensus badge — under a new name.
#
# ⚠ `who` is enforced by HOW, never by family — signature and override require it,
# mechanical and agreement do not. For an `agreement` record the accountability is
# `passes >= 3` plus `run.id`; setting `who` to name the panel is good practice and is
# deliberately NOT a rule, because a forced field produces placeholder values and a
# placeholder attribution is worse than an honest absence.
#
# ⚠ NOTHING SIGNS A RECORD CRYPTOGRAPHICALLY. `Ledger.sign()` is a verb, not a
# signature: its authority is that the stream is append-only, validated, and binds the
# verdict to content by git blob id. §2 rules a key out — a local key is readable by
# the actor it defends against, and the value here is capability removal and
# auditability, not authentication.
#   delegated    ONE agent round, judged under a NAMED BRIEF, claiming no consensus.
#                V17 requires `who` (which gate) and, on a PASS, `evidence` naming the
#                brief's blob. Added 2026-08-25.
#
# ⚠⚠ THE COMMENT ABOVE USED TO REFUSE THIS VALUE, AND ITS ARGUMENT WAS A NON-SEQUITUR.
# It said a fifth value for "one agent judged it" would "re-open precisely what V3
# exists to close — single-pass AI verdicts wearing a consensus badge — under a new
# name." V3 closes MISLABELLING: a single pass claiming `agreed == passes >= 3`. The
# defect is the false consensus claim, not the fact that an agent judged. A value that
# says honestly "one delegated agent, under this brief" wears no badge at all. V3 is
# untouched and still closes exactly what it closed.
#
# ⚠⚠ AND THE ROUTE IT RECOMMENDED INSTEAD WAS TRANSITIONAL SCAFFOLDING READ AS DESIGN.
# "A human accepting... the sanctioned cheap route WHILE EMITTERS ARE LANDING" — its
# own expiry condition, written into it. The emitters landed 2026-08-25. Meanwhile the
# stream proved the cost: NINE agent review records, every one a FAIL. No delegated
# review had ever recorded a PASS, because there was no honest way to.
#
# ⚠ Tim, 2026-08-25: "the entire idea having these agents is so that I can delegate
# trust to them." That intent appeared in NEITHER contract, which is why a stale
# comment could quietly overrule it.
#
# ⚠ ACCOUNTABILITY WITHOUT AUTHENTICATION, WHICH IS ALL THIS SYSTEM EVER CLAIMED (§2
# rules out keys; `sign` concedes attribution is not authentication). The answer to
# "who decided this" for a delegated agent is NOT a process identity — it is the BRIEF.
# `evidence` names it, so editing the brief moves a blob the record names, the key goes
# STALE and the gate re-runs. A delegated verdict cannot outlive the instructions it
# was made under. Same machinery as V16, pointed at review instead of checkers.
#   panel        N readers ran INDEPENDENTLY and a stated THRESHOLD agreed. Added 2026-09-27 on
#                Tim's ruling, and the vocabulary gap it fills had been open and NAMED since
#                2026-09-08: `copy_editor._module_why` recorded *"TENSION, unresolved on purpose:
#                the brief's tally rule is 2-of-3 and V3 requires unanimity for a PASS under
#                `agreement`"*, deferred on the explicit condition that `copy_editor` was
#                "admitted by nothing so nothing is gated on the answer". Admitting it at push
#                expired that condition, and the first real panel run hit the gap immediately.
#
# ⛔⛔ IT IS A NEW VALUE RATHER THAN A RELAXATION OF V3, AND THAT IS THE WHOLE POINT. Relaxing V3
# to price a threshold would retroactively change what 291 stored `agreement` records MEAN — they
# assert unanimity today, and afterwards no reader could tell which kind they were looking at.
# That is the two-meanings-one-value defect the exit-code section forbids. `agreement` is
# untouched and still means unanimous.
#
# ⚠ AND THE SCHEMA ALREADY ARGUED THIS IS THE FREE CHANGE, which is why it was available: "A NEW
# enum value has no existing traffic to brick — every rule here could only ever refuse a record
# that does not exist yet." Same argument that admitted `delegated` on 2026-08-25, for the same
# reason: a real review shape with no honest way to record it.
#
# ⭐⭐ THE THRESHOLD LIVES ON THE RECORD *AND* HAS A POLICY FLOOR, and both halves are load-bearing.
# The record states what APPLIED, so a later policy edit cannot silently re-interpret a stored
# verdict — the freeze lesson. Policy states the MINIMUM (`policy.panel.min_threshold`, default 2)
# so a record cannot claim `threshold: 1`, which would be a single agent wearing a panel badge:
# precisely what V3 exists to stop.
#
# ⚠⚠ WHAT MAKES A VOTE SAFE HERE IS NOT THIS VALUE — IT IS V18, AND IT ALREADY WORKED.
# `SEVERITY_ON_A_PASS` is `("ordinary",)`, so a dissenting reader who grades BEDROCK or BLOCKING
# makes a passing record UNREPRESENTABLE however the tally fell. **The threshold only ever decides
# ORDINARY matters; a serious dissent is not outvoted, it refuses the PASS.** So this value is
# safe exactly as long as findings UNION across readers and only the VERDICT is voted — which the
# consumer's brief states in terms and which THIS SERVER CANNOT ENFORCE, because it sees only what
# the record carries and not how many readers found what. An emitter obligation, said out loud
# rather than implied to be checked.
DECIDED_HOW = ("mechanical", "agreement", "signature", "override", "delegated", "panel")

# ⛔⛔ THE TWO VALUES ONLY A HUMAN MAY WRITE, AND SINCE 2026-11-25 ONLY THROUGH signApprove.
# `who` is never verified, so until then any caller of `sign`, `override` or `append` could write
# "Tim" — measured that day: 83 signature/override records in the live stream (1 genesis, 20
# through the `sign`/`override` tools, 62 through plain `append`), none distinguishable from one an agent wrote. The ZeroParadox session was stopped from
# doing exactly that only by the Claude Code classifier, twice, which made Tim's desktop console
# the only route left. Tim's ruling that day: queue the exact record (any session), and approve
# those bytes behind an ask rule on a server registered for one project only — publishRobot's
# shape. `Ledger(human_route=True)` is how signApprove opens the door; nothing else sets it.
HUMAN_ONLY_HOWS = ("signature", "override")

# The primary key. Everything else in the record is payload determined by it.
KEY_FIELDS = ("step", "basis.value", "revision")

TOP_LEVEL = ("schema", "id", "step", "tier", "verdict", "reason", "basis",
             "subjects", "evidence", "outstanding", "failing", "decided", "inputs",
             "revision", "cost", "run")

# ⚠⚠ `failing` — WHAT A FAIL INDICTS, WHICH IS NOT WHAT IT EXAMINED. Added 2026-09-02
# after a wide FAIL condemned an entire sixteen-commit push.
#
# `subjects` answers "what bytes did this verdict look at" and is the basis of COVERAGE.
# Before this field, a FAIL had no way to say "…and only these two of them are bad", so
# its coverage set WAS its indictment set. `check_checkers` examined 24 checkers, failed
# on one, and emitted a single FAIL over all 24 — 23 of which carried blobs identical to
# the clean tip's. Worst-verdict-wins then read FAIL for every commit sharing those 23
# innocent blobs, including one that predated the bad file existing at all.
#
# ⭐ THIS IS THE CONTENT-KEYED RULE IN THE DIRECTION IT WAS MISSING. Coverage already
# demanded proof that THESE EXACT BYTES were examined; condemnation is the same claim
# with the sign flipped, and it was travelling freely to bytes nobody had judged.
#
# ⚠ ABSENT MEANS ALL SUBJECTS ARE INDICTED — the pre-existing reading exactly, so no
# historical FAIL is weakened by this field arriving. A wide FAIL is corrected by
# re-emitting it at a HIGHER REVISION carrying `failing`; the stream is append-only and
# nothing is withdrawn.
#
# ⚠ Entries need not be subjects and need not exist at HEAD. `check_checkers` indicts a
# `(roster)` pseudo-path for roster-level findings, which is a real indictment that is
# not a file; nothing resolves these to content, so naming it is honest and inert.

# ⚠⚠ `outstanding` — FINDINGS THAT SURVIVE A PASS, AND THE ONLY SEVERITY ALLOWED ON
# ONE IS "ordinary". Added 2026-08-26 for STOP-ORDINARY.
#
# ZeroParadox's `R-LOOPCAP` gives a review round three outcomes, not two: BEDROCK runs
# up to 5 rounds and MUST NOT SHIP; ORDINARY runs 2 and then STOPS AND PROCEEDS.
# Editorial round 6 returned STOP-ORDINARY — all bedrock items verified fixed on the
# rendered PDF bytes, four ordinary findings left, cap reached. The process has a word
# for that state and means "proceed"; the ledger had only pass and fail, so the agent
# recorded FAIL and said so plainly rather than papering over it.
#
# ⚠⚠ A CLEAN PASS AND A CAPPED PASS ARE DIFFERENT FACTS AND MUST NOT RENDER ALIKE. One
# says nothing was found. The other says things WERE found, were judged ordinary, and
# the loop was capped. Collapsing them rebuilds the exact ambiguity this ledger exists
# to remove — the same argument that made `BACKFILLED` a finding rather than a
# footnote. So the verdict is PASS and it admits, but the findings stay ATTACHED to
# the record instead of evaporating into prose.
#
# ⚠ THE ACCOUNTABILITY THIS NEEDS ALREADY EXISTS. V17 requires `who` on every
# delegated record and `evidence` naming the brief on a delegated PASS, so "who
# claimed ordinary" and "under which instructions" are answered without a new field.
SEVERITY_ON_A_PASS = ("ordinary",)

# ⚠⚠ `evidence` IS NOT `inputs`, AND THE DISTINCTION IS WHY THIS FIELD EXISTS.
# V16 was specified as "the checker module's blob ID in `inputs`". It cannot go
# there: V4 requires every `inputs` entry to name a RECORD ALREADY IN THE STREAM
# (§9b: "aggregate steps must name every record they aggregated"), so a blob id in
# `inputs` is refused by V4 before V16 ever reads it. The two fields answer
# different questions and collapsing them would make V4 unable to tell an
# aggregate's predecessor from a checker's own source:
#
#   inputs     WHICH VERDICTS this one rests on   -> record keys, step@basis#revision
#   evidence   WHICH CODE reached this verdict    -> {path, git_blob_id}, same shape
#              as `subjects`, because it is the same kind of claim about content
#
# ⚠ It is NOT `subjects` either. `subjects` is what the verdict is ABOUT, and it
# feeds `coverage()` — putting the checker module there would have the checker
# certifying its own source as reviewed corpus. `inventory` does treat evidence
# like a switch for STALENESS (edit the checker, the key goes stale), which is the
# whole point of recording it; it just never counts as coverage.

# Separators chosen so the key stays greppable and unambiguous. A git ref may
# legally contain '#', so `basis.value` is checked for it rather than escaped —
# a one-line guard, not an encoding contract.
KEY_SEP_BASIS = "@"
KEY_SEP_REVISION = "#"


def serialise(obj: Any) -> str:
    """One JSONL line. Sorted keys only so diffs stay readable — nothing depends
    on this encoding for identity any more."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def record_key(record: dict) -> str:
    """`step@basis#revision` — the whole identity, in a form a human can read.

    `inputs` entries reference this, so a chain is legible in the raw stream:
    `preflight@b5912c5a…#0` names its predecessor plainly instead of pointing at
    a 64-character digest that has to be looked up to mean anything.
    """
    basis = (record.get("basis") or {}).get("value") or ""
    return (f"{record.get('step')}{KEY_SEP_BASIS}{basis}"
            f"{KEY_SEP_REVISION}{record.get('revision', 0)}")


def key_is_ambiguous(record: dict) -> bool:
    """True when `basis.value` contains the revision separator.

    Git permits '#' in a ref name, so a pathological ref could make the key
    parse two ways. Refusing it costs a rename; escaping it would reintroduce the
    encoding contract this design exists to avoid.
    """
    return KEY_SEP_REVISION in ((record.get("basis") or {}).get("value") or "")


def empty_record(**over: Any) -> dict:
    """A structurally complete record with every key present.

    Only-leaf-nulls, as the sibling registry does it: a key that can be absent is
    a key whose absence someone will read as a value.
    """
    rec = {
        "schema": SCHEMA_ID,
        "id": None,
        "step": None,
        "tier": "M",
        "verdict": None,
        "reason": None,
        "basis": {"kind": None, "value": None, "resolved_from": None},
        "subjects": [],
        "evidence": [],
        "outstanding": [],
        "decided": {"how": "mechanical", "passes": 1, "agreed": 1, "who": None},
        "inputs": [],
        "revision": 0,
        # ⛔⛔ `usd` DEFAULTED TO 0.0 UNTIL 2026-09-26 AND THAT WAS THIS FILE'S OWN RULE
        # BROKEN TWO LINES BELOW ITS STATEMENT. Measured that day across the live stream:
        # 5,928 of 5,940 records carry `{"seconds": null, "usd": 0.0}` byte-identically, and
        # **0 records in 5,940 carry a populated value in any cost sub-field.** So `0.0` was
        # never a measurement — it was the absence of one, wearing the costume of a figure.
        #
        # ⚠ AND IT CONFLATED TWO FACTS THAT ARE NOT THE SAME FACT: a step that spent real
        # money and did not report it, and a step that CANNOT spend money, render as the same
        # bytes. `required.v2.json` registers 30 step types and `total_cost_usd`
        # is read in exactly ONE file across their tree — `agent_gate.py`, which can spend;
        # the other 29 are mechanical checkers with no model call in them. It and it reads a real
        # `total_cost_usd` off the SDK envelope — then formats it into its `reason` PROSE
        # (`"…, $%.3f. ADVISORY: …"`), so the fleet's only true dollar figure lives in a
        # free-text field while the structured field beside it says 0.0. A right number in the
        # wrong object, which is the defect this repository is named for.
        #
        # ⭐ Tim, 2026-09-26: *"I don't think that the actual US dollars cost is of particular
        # use or honestly something that's all of that measurable… I would think that the wall
        # clock time would be a hell of a lot more interesting."* He is right, and the count is
        # the argument: `seconds` is measurable by all 30 emitters with no conversion factor;
        # `usd` by one of 30. So `seconds` is what V22 makes mandatory and `usd` stays
        # OPTIONAL — requiring it would force 30 checkers to assert a 0.0 none of them can
        # honestly claim, which is the defect above with a rule behind it.
        #
        # ⚠ `seconds_prices` IS NOT DECORATION. Never report a number without naming what it
        # prices (§"A CLAIM IS NOT A MEASUREMENT"): a wall clock measured from an emitter
        # module's import is a LOWER BOUND on the step, one measured around `main()` is the
        # step, and one measured across a process that ran two steps is neither. The same
        # `cap_prices` pattern `gitrobot_server/results.py:FlightRow` already carries, for the
        # same reason — a caller comparing an elapsed time against the wrong object.
        "cost": {"seconds": None, "seconds_prices": None, "usd": None,
                 "lock_wait_seconds": None},
        "run": {"id": None, "started": None, "config_sha": None, "env": {}},
    }
    rec.update(over)
    return rec


def payload(record: dict) -> dict:
    """Everything the key does NOT determine — used to tell a duplicate append
    (same key, same payload: dedupe) from a conflict (same key, different payload:
    V11 refuses). Observational fields are excluded: how long a write waited or
    what a run was called must not make the same fact look like a different one.
    """
    return {
        "verdict": record.get("verdict"),
        "reason": record.get("reason"),
        "tier": record.get("tier"),
        "subjects": sorted(
            ((s.get("path"), s.get("git_blob_id")) for s in record.get("subjects") or []),
            key=lambda t: (t[0] or "", t[1] or "")),
        "evidence": sorted(
            ((e.get("path"), e.get("git_blob_id")) for e in record.get("evidence") or []),
            key=lambda t: (t[0] or "", t[1] or "")),
        "outstanding": sorted(
            ((o.get("severity"), o.get("note"), o.get("path"))
             for o in record.get("outstanding") or []),
            key=lambda t: tuple(x or "" for x in t)),
        "decided": record.get("decided"),
        "inputs": sorted(record.get("inputs") or []),
        "basis_kind": (record.get("basis") or {}).get("kind"),
    }
