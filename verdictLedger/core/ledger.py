"""The composition root: config + store + validation, and every write path.

Everything enforceable lives here so `core` is a working library and CLI with no
MCP installed — same separation the two sibling servers keep. The MCP layer is
transport and enforces nothing.

⚠ There is exactly ONE validation implementation and it is here. `record.py` is a
thin client that serialises and posts; it holds no rules. That is what makes the
mirror defect unrepresentable rather than merely discouraged.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from core import config as config_mod
from core import schema, validate as validate_mod
from core.errors import ConfigError, Unavailable, UsageError, ValidationFailure
from core.store import GENESIS_STEP, SqlStore, Store


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ⚠ TAKEN FROM `schema`, NEVER RESTATED. The vocabulary is declared once at
# `schema.VERDICTS`; a second copy here would be a list that drifts silently and then
# disagrees with the validator about what a verdict is. (The first draft of this line
# invented a fourth value, `WITHDRAWN`, that no record has ever carried — which is
# exactly the drift, arriving before the code had even landed.)
_VERDICTS = set(schema.VERDICTS)


class Ledger:
    def __init__(self, data_path=None, *, policy_path=None, required_path=None,
                 human_route: bool = False):
        # ⛔⛔ THE ONE SWITCH THAT LETS A `signature` OR `override` RECORD BE WRITTEN. Only
        # signApprove (:8015, registered for one project, every call behind an ask rule) sets
        # it, after the human has approved the exact payload. See `schema.HUMAN_ONLY_HOWS`.
        # ⚠ It is a constructor argument and never an environment variable: an env flag would
        # be one `set` away for any process that can start a server, and the point is that the
        # :8011 process — the one every session can reach — has no code path that sets it.
        self.human_route = bool(human_route)
        self.data_path = Path(data_path or os.environ.get(
            "ZPLEDGER_DATA", Path(__file__).resolve().parents[1] / "data" / "records.jsonl"))
        # ⚠ Config failure is not fatal at construction — it is a SERVED state.
        # An unloadable policy must make every gated action refuse with a reason,
        # not crash the process into a restart loop the supervisor cannot fix.
        self.config_error: Optional[str] = None
        try:
            self.config = config_mod.load(policy_path, required_path)
        except ConfigError as exc:
            self.config = None
            self.config_error = str(exc)
        lock = self.config.lock if self.config else {"soft_seconds": 5, "hard_seconds": 30}
        # ⛔ THE BACKEND IS NAMED, NEVER INFERRED FROM WHICH FILES HAPPEN TO EXIST (2026-12-04).
        # Under `sqlite`, records.jsonl is an EXPORT that lags the database between exports; a
        # process that guessed "jsonl" from its presence would serve that stale copy as the
        # truth and append to it, forking the ledger. So jsonl mode refuses outright when the
        # database exists, and sqlite mode refuses when only a non-empty export exists.
        backend = os.environ.get("ZPLEDGER_BACKEND", "jsonl").strip().lower()
        db_path = Path(os.environ.get("ZPLEDGER_DB") or str(self.data_path) + ".sqlite3")
        if backend == "sqlite":
            self.store = SqlStore(self.data_path, db_path, soft_seconds=lock["soft_seconds"],
                                  hard_seconds=lock["hard_seconds"])
        elif backend == "jsonl":
            if db_path.exists():
                raise Unavailable(
                    f"ZPLEDGER_BACKEND is jsonl (or unset) but the ledger database {db_path} "
                    f"exists: {self.data_path} is only its export and may be stale. Set "
                    f"ZPLEDGER_BACKEND=sqlite; to roll back, export first, then move the "
                    f"database aside.")
            self.store = Store(self.data_path, soft_seconds=lock["soft_seconds"],
                               hard_seconds=lock["hard_seconds"])
        else:
            raise UsageError(f"ZPLEDGER_BACKEND={backend!r} is not a backend",
                             "set ZPLEDGER_BACKEND to 'sqlite' or 'jsonl' (the default)")

    # -- guards ----------------------------------------------------------------

    def _require_config(self) -> config_mod.Config:
        if self.config is None:
            raise ConfigError(
                f"{self.config_error} — the ledger serves UNDECIDED and every gated "
                f"action refuses. It must never fall back to a built-in default, "
                f"because that is a second copy of the policy and the weaker one is "
                f"the copy nobody notices.")
        return self.config

    # -- validation ------------------------------------------------------------

    def _prepare(self, record: dict) -> dict:
        """Normalise a caller's record into the form that would be STORED.

        ⚠ `validate` and `append` MUST share this. A preview that judges the raw
        record while the write judges a stamped one is a preview that lies — it
        would report V10 against every client record, since the client leaves
        `config_sha` for the server to fill in.
        """
        cfg = self._require_config()
        rec = schema.empty_record()
        if isinstance(record, dict):
            rec.update({k: v for k, v in record.items() if k in schema.TOP_LEVEL})
            for extra in sorted(set(record) - set(schema.TOP_LEVEL)):
                rec[extra] = record[extra]    # kept so V7 can reject it BY NAME
        rec.setdefault("run", {})
        if not (rec["run"].get("config_sha") or "").strip():
            # ⚠⚠ DO NOT STAMP OVER A CALLER WHO USED THE OLD NAME. `run.policy_sha`
            # was renamed to `run.config_sha` on 2026-08-25. A caller still sending a
            # real value under the old key believes it has pinned the bar its verdict
            # is judged against; stamping the current sha would honour neither the
            # value nor the intent, and would do it SILENTLY — the caller's next
            # question ("why does my record name a different config?") has no
            # findable answer. Left blank, V10 fires and names the rename.
            #
            # ⚠ A null or empty old key is the ordinary pre-rename client and is
            # ignored, not refused: it pinned nothing, so nothing is being overridden.
            if not (rec["run"].get("policy_sha") or "").strip():
                rec["run"]["config_sha"] = cfg.config_sha
        if not rec["run"].get("started"):
            rec["run"]["started"] = _now()
        rec["id"] = schema.record_key(rec)
        return rec

    def validate(self, record: dict) -> dict:
        cfg = self._require_config()
        rec = self._prepare(record)
        violations = validate_mod.validate(
            rec, config=cfg, existing_ids=self.store.ids(), tips=self.store.tips(),
            known_config_shas=self.store.config_shas() | {cfg.config_sha},
            # ⚠ V22's ratchet memory. It is passed HERE and nowhere else, because this is the
            # only production call site — `append` routes through this method. A test pins
            # that it keeps arriving: V22 cannot evaluate without it and `None` is
            # indistinguishable from "no step has ever reported", so a silently dropped
            # kwarg would disable the rule while every test about the rule kept passing.
            timed_steps=self.store.steps_timing())
        # ⚠⚠ `error_type` HERE BECAUSE THIS REFUSAL IS *RETURNED*, NOT RAISED — AND THAT MADE
        # IT THE ONE REFUSAL ON THE FLEET WITHOUT IT. `_guard` builds its reply as
        # `{"ok": True, **result}` and attaches `error_type` in its `except` branches. A
        # raised `ValidationFailure` (append) or `UsageError` (find) therefore carries the
        # field; this method RETURNS its refusal, so the spread quietly overwrote `ok` to
        # False and no except branch ever ran.
        #
        # ⛔ AND IT WAS ABSENT FROM PRECISELY THE PATH WE TELL CALLERS TO USE. `validate` is
        # the no-write dry run — the answer to "how do I test a record without appending one"
        # — so the tool a caller reaches for to classify a problem was the tool that would not
        # say what kind of problem it was. Measured 2026-09-06 by the consumer, who went
        # looking for the field on the wire after being told it was on every refusal, could
        # not find it, and built a whole extra `status` round trip to recover the distinction
        # by other means. That claim was mine and it was wrong.
        #
        # ⚠ Keyed on `violations`, never on `ok`: an empty violation list IS a pass and must
        # not acquire an error type. Absence of a problem is not a kind of problem.
        result = {"ok": not violations, "errors": violations}
        if violations:
            result["error_type"] = "validation"
        return result

    # -- writing ---------------------------------------------------------------

    def _require_human_route(self, how, op: str) -> None:
        """Refuse a human-only record on a ledger that was not opened by signApprove."""
        if how in schema.HUMAN_ONLY_HOWS and not self.human_route:
            tool = "queue_override" if how == "override" else "queue_sign"
            extra = ", evidence" if how == "signature" else ""
            raise UsageError(
                f"{op} cannot write decided.how {how!r} here: since 2026-11-25 a {how} is "
                f"written only after Tim approves its exact bytes on signApprove, because "
                f"`who` is never verified and any session could otherwise sign as him",
                f"call verdictLedger `{tool}` with the same fields (step, subjects, who, reason, "
                f"basis, tier{extra}). It validates the record without writing it and queues "
                f"it; `pending_signatures` lists the queue. Tim then approves those bytes from "
                f"the mcp-mayhem session, and the record is written at that moment. Nothing an "
                f"agent can call writes it directly.")

    def append(self, record: dict) -> dict:
        """Validate, then append. Idempotent on identical identity (§4b).

        ⛔ Refuses `signature`/`override` unless this ledger is signApprove's — see
        `_require_human_route`. `validate` (the dry run) is NOT fenced: knowing a record
        would pass is harmless, and `queue_sign` relies on it."""
        decided = record.get("decided") if isinstance(record, dict) else None
        how = decided.get("how") if isinstance(decided, dict) else None
        self._require_human_route(how, "append")
        return self._append(record)

    def _append(self, record: dict) -> dict:
        """The unfenced write. Called by `append` after the fence, by `seed_genesis` (whose
        `signature` is the server's own floor marker, written once, never a person's), and by
        `_decided` after `sign`/`override` have checked the fence themselves."""
        rec = self._prepare(record)
        result = self.validate(rec)
        if not result["ok"]:
            self.store.bump("invalid_appends")
            # ⭐⭐ THE INVERSION, FIXED. Until 2026-09-07 this bumped one global counter and
            # nothing else, so a step whose record was REFUSED rendered as MISSING —
            # indistinguishable from never having run. Absence rendering as absence when it
            # was a FAILURE TO PRODUCE A VALUE, and the only instrument that could see it was
            # the call log, which is explicitly not evidence because it rotates.
            #
            # ⚠ Tim, 2026-09-07: *"fix the inversion."* And ZeroParadox, whose defects this
            # makes visible, did not object: *"I would rather my defects be visible than have
            # my silence read as the corpus's silence."*
            self.store.record_refusal(
                step=(rec.get("step") or ""),
                rule=(result["errors"][0].split(":")[0] if result.get("errors") else "?"),
                when=_now())
            raise ValidationFailure(result["errors"])

        existing = self.store.get(rec["id"])
        if existing is not None:
            # Same key AND same payload = the same fact stated twice. A same-key
            # DIFFERENT-payload record never reaches here: V11 refuses it above as
            # branching, which is the distinction the key alone cannot draw.
            return {"id": rec["id"], "appended": False,
                    "reason": "identical record already present"}

        self.store.append(rec)
        # ⭐⭐ AN ACCEPTED RECORD RETIRES THE STEP'S REFUSAL. Until 2026-09-18 nothing ever
        # cleared the sidecar, which is precisely why `can_push` could not consult it — see
        # `Store.clear_refusal`. With this, "a claim about this step was refused" becomes a
        # condition with an END, so it can be allowed to BLOCK without blocking forever.
        # ⚠ AFTER the write, never before: a refusal must not be retired by a record that then
        # fails to land, and a sidecar write must never be the reason an append fails.
        self.store.clear_refusal(rec.get("step") or "")
        return {"id": rec["id"], "appended": True}

    def seed_genesis(self, commit: str, note: Optional[str] = None) -> dict:
        """The floor below which `crossref` claims nothing (§9a).

        ⚠ It is a fact about when RECORDING began — never a claim that earlier work
        was verified. Without it, crossref reports every prior commit as an orphan
        forever, and a warning nobody can act on is one people learn to scroll past.
        """
        cfg = self._require_config()
        if self.store.genesis() is not None:
            return {"id": self.store.genesis()["id"], "appended": False,
                    "reason": "genesis already recorded"}
        rec = schema.empty_record(
            step=GENESIS_STEP, tier="H", verdict="PASS",
            reason=None,
            basis={"kind": "ref", "value": commit, "resolved_from": "explicit"},
            subjects=[{"git_blob_id": commit, "path": "<genesis>"}],
            decided={"how": "signature", "passes": 1, "agreed": 1,
                     "who": os.environ.get("ZPLEDGER_ACTOR", "operator")},
            run={"id": f"genesis-{commit[:12]}", "started": _now(),
                 "config_sha": cfg.config_sha,
                 "env": {"note": note or "records begin here; nothing before it is claimed"}},
        )
        return {**self._append(rec), "commit": commit}

    def sign(self, *, step: str, subjects: list, who: str, reason: str,
             basis: dict, tier: str = "H", run_id: Optional[str] = None,
             evidence: Optional[list] = None, env: Optional[dict] = None) -> dict:
        """ACCEPT — "you are right, we ship anyway". The FAIL stands as carried debt."""
        self._require_human_route("signature", "sign")
        if not (who or "").strip():
            raise UsageError(
                "sign requires who — an anonymous human pass is V5",
                "call sign(who=<the person accepting this>, …). `who` is a person, not an "
                "agent id: signing is a human ACCEPT of a standing FAIL as carried debt, and V12 "
                "later checks it is not the party the finding was raised against.")
        return self._decided(step=step, subjects=subjects, basis=basis, tier=tier,
                             how="signature", who=who, reason=reason, run_id=run_id,
                             evidence=evidence, env=env)

    def override(self, *, step: str, subjects: list, who: str, reason: str,
                 basis: dict, tier: str = "H", run_id: Optional[str] = None,
                 env: Optional[dict] = None) -> dict:
        """REGRADE — "you are wrong, the gate erred".

        ⚠ Feeds the OPPOSITE signal to `sign` and must never share its code path: an
        accept is corpus debt, an override is evidence the STEP is defective.
        """
        self._require_human_route("override", "override")
        if not (who or "").strip():
            raise UsageError(
                "override requires who",
                "call override(who=<the person regrading it>, …). ⚠ An override asserts the GATE "
                "was wrong, so V12 requires `who` to differ from whoever signed the revision it "
                "replaces — a finding sudo-ed away by the party it was raised against is the one "
                "move that could unmake every other rule.")
        return self._decided(step=step, subjects=subjects, basis=basis, tier=tier,
                             how="override", who=who, reason=reason, run_id=run_id, env=env)

    def narrow(self, *, record_id: str, failing: list, reason: Optional[str] = None,
               run_id: Optional[str] = None) -> dict:
        """⭐⭐ NARROW AN EXISTING FAIL'S INDICTMENT — the sanctioned correction for a wide FAIL.

        Re-emits the record at `revision + 1` with `failing` set, copying `subjects`, `evidence`,
        `basis`, `step` and `tier` **verbatim from the stored record**. Nothing is edited and
        nothing is withdrawn; the original stays readable, and `_index` resolves each content key
        to the highest revision, so the correction supersedes per content.

        ⚠⚠ THE POINT IS THAT THE SUBJECTS ARE NOT RETYPED. ZeroParadox, asked to correct two wide
        FAILs, could see only three routes and rejected all three: hand-author the emit
        (*"retyping 24 blob ids per record into a permanent stream, and transcription risk on an
        append-only record is exactly the wrong risk to take"*), recompute in a worktree carrying
        the OLD checker module, or add a `revision` passthrough to `emit_verdict` — which its own
        docstring forbids, because `revision` is a chain and using it to carry a second
        SIMULTANEOUS verdict would make a split look like a supersession. **All three were right
        to refuse.** This is the fourth route and it has none of those costs: the bytes come from
        the record, the revision comes from the store, and the operation can only ever narrow.

        ⚠ IT CAN ONLY NARROW. The verdict stays FAIL and the subject set is unchanged — this is
        not a route to regrade a FAIL into a PASS. That is `override`, it requires `who`, and it
        feeds the opposite signal on purpose.
        """
        original = self.store.get(record_id)
        if original is None:
            raise UsageError(
                f"no record {record_id!r} — narrow corrects a record that exists",
                "pass a record_id that is present in the stream: find(step=…, verdict='FAIL') "
                "lists them with their ids, and `get(record_id)` confirms one before you narrow "
                "it.")
        if original.get("verdict") != "FAIL":
            raise UsageError(
                f"narrow applies to a FAIL; {record_id!r} is {original.get('verdict')!r}",
                "pass the id of a record whose verdict is FAIL. ⚠ `failing` names what a FAIL "
                "INDICTS and is meaningless on any other verdict; to regrade a FAIL into a PASS "
                "use override(who=…), which is a different claim and feeds the opposite signal.")
        if not failing:
            raise UsageError(
                "narrow requires a non-empty failing list — an empty indictment resolves to a "
                "PASS at every path",
                "pass failing=[<at least one path this record examined>]. To leave every subject "
                "indicted, make no call at all: an ABSENT `failing` already means all-subjects, "
                "which is why empty and absent must not be spelled the same way.")
        subject_paths = {s.get("path") for s in (original.get("subjects") or [])}
        if not (set(failing) & subject_paths):
            raise UsageError(
                f"none of {sorted(failing)} is a subject of {record_id!r}",
                f"include at least one path from this record's own subjects — "
                f"`get({record_id!r})['subjects']` lists them. ⚠ Entries that are not subjects "
                f"are inert for resolution, so a list of only pseudo-paths would EXONERATE the "
                f"record rather than narrow it; a pseudo-path may ride alongside a real subject, "
                f"never alone.")

        # ⛔⛔ REFUSE TO RESURRECT A FAIL THAT A LATER VERDICT ALREADY SUPERSEDED.
        # Narrowing re-emits at a HIGHER revision, and revision is what decides ownership of a
        # content key — so narrowing a spent FAIL lifts it back ABOVE the PASSes that overtook
        # it. Measured 2026-09-02 in simulation: narrowing all six `check_checkers` FAILs put
        # `check_codebox.py@e64f7d16` — the TIP's own bytes, fixed at `972f8c2a` and passed
        # twice since — back under a FAIL and condemned the tip. Narrowing only the two records
        # that were genuinely current cleared every FAIL in the range.
        #
        # ⭐ ZeroParadox predicted this shape from the record alone and asked me not to build
        # the tip-green leg until it was settled. They were right that it bites — it bites
        # through REVISION rather than through blob-presence, and this is where it is stopped.
        from core import inventory as _inv
        by_content, _bp, _lg, _ev, _evc, _evs = _inv._subject_index(self.store.records())
        step = original.get("step")
        superseded = []
        for s_ in original.get("subjects") or []:
            if s_.get("path") not in set(failing):
                continue
            owner = by_content.get((step, s_.get("path"), s_.get("git_blob_id")))
            if owner is not None and owner.get("id") != record_id:
                superseded.append((s_.get("path"), owner.get("id")))
        if superseded:
            detail = "; ".join(f"{p} is now held by {oid}" for p, oid in superseded[:4])
            raise UsageError(
                f"{record_id!r} has already been SUPERSEDED on the bytes it would indict "
                f"({detail})",
                "narrow only a record that still OWNS the content keys it would indict — one "
                "whose bytes no later verdict has overtaken. ⚠ If the later verdict is itself "
                "wrong, record a NEW verdict about those bytes (or override it); do not narrow "
                "this one, because narrowing re-emits at a higher revision and revision is what "
                "decides ownership, so it would lift a spent FAIL back above what overtook it.")

        cfg = self._require_config()
        key = (original.get("step"), (original.get("basis") or {}).get("value"))
        tip = (self.store.tips().get(key) or {}).get("latest")
        revision = (tip.get("revision", 0) + 1) if tip else 1
        rec = schema.empty_record(
            step=original["step"], tier=original.get("tier", "M"), verdict="FAIL",
            reason=reason or original.get("reason"),
            basis=original.get("basis"),
            # ⚠ VERBATIM. Copied, never recomputed and never retyped — that is the whole value.
            subjects=list(original.get("subjects") or []),
            evidence=list(original.get("evidence") or []),
            revision=revision,
            decided=dict(original.get("decided") or {}),
            # ⛔⛔ `cost` IS CARRIED FOR THE SAME REASON AND IT WAS MISSED UNTIL V22 LANDED.
            # Found 2026-09-26 by the existing suite, not by review: the moment V22 ratcheted
            # `check_invariants`, `test_narrow_supersedes_at_a_higher_revision_without_retyping
            # _subjects` began failing with V22 — because this builder copied subjects,
            # evidence, decided and reason, and dropped the one field a new rule had just made
            # mandatory. **A server-side operation that cannot satisfy its own server's
            # validator**, which is the unreachable-remedy shape V11's message was rewritten to
            # warn about, arriving here by the same route: a rule added without walking the
            # operations that construct records on this side.
            #
            # ⚠ AND CARRYING IT FORWARD IS THE HONEST ANSWER, NOT MERELY THE CONVENIENT ONE. A
            # narrow re-emits the SAME examination with its indictment reduced; the wall clock
            # that produced it is still the wall clock that produced it, and the original's
            # `seconds_prices` still describes that number truthfully. Recomputing a duration
            # here would price THIS server's copy operation and label it as the checker's run —
            # a true value read against the wrong object, in the field added to stop exactly
            # that.
            cost=dict(original.get("cost") or {}),
            run={"id": run_id or os.environ.get("ZPLEDGER_RUN") or f"narrow-{_now()}",
                 "started": _now(), "config_sha": cfg.config_sha, "env": {}},
        )
        rec["failing"] = list(failing)
        return self.append(rec)

    def preview_decided(self, *, how: str, step, subjects, basis, tier, who, reason,
                        evidence=None) -> dict:
        """The record `sign`/`override` WOULD write right now, and whether it would pass. Writes
        nothing and is not fenced — `queue_sign` uses it so Tim is never asked to approve a
        record the validator will refuse.

        ⚠ The revision is computed against the stream AS IT IS NOW. By approval time another
        record may have taken it, so signApprove rebuilds from the same fields rather than
        storing this one; what Tim approves is the FIELDS, never a revision number."""
        if how not in schema.HUMAN_ONLY_HOWS:
            raise UsageError(f"preview_decided builds a human record; got how {how!r}",
                             f"pass how as one of {schema.HUMAN_ONLY_HOWS} — the two record "
                             f"kinds that only a human may write. Any other `how` is an agent "
                             f"or mechanical record and goes through `append` directly.")
        if not (who or "").strip():
            raise UsageError(f"{how} requires who",
                             "pass who=<the person deciding>. A human record names its human.")
        rec = self._build_decided(step=step, subjects=subjects, basis=basis, tier=tier,
                                  how=how, who=who, reason=reason, run_id=None,
                                  evidence=evidence if how == "signature" else None)
        return {"record": self._prepare(rec), **self.validate(rec)}

    def _decided(self, *, step, subjects, basis, tier, how, who, reason, run_id,
                 evidence=None, env=None) -> dict:
        return self._append(self._build_decided(
            step=step, subjects=subjects, basis=basis, tier=tier, how=how, who=who,
            reason=reason, run_id=run_id, evidence=evidence, env=env))

    def _build_decided(self, *, step, subjects, basis, tier, how, who, reason, run_id,
                       evidence=None, env=None) -> dict:
        cfg = self._require_config()
        key = (step, (basis or {}).get("value"))
        tip = (self.store.tips().get(key) or {}).get("latest")
        revision = (tip.get("revision", 0) + 1) if tip else 0
        rec = schema.empty_record(
            step=step, tier=tier, verdict="PASS", reason=reason,
            basis=basis, subjects=list(subjects or []), revision=revision,
            # ⭐⭐ `evidence` ON A HUMAN DECISION, ADDED 2026-09-27 ON TIM'S RULING, BECAUSE
            # WITHOUT IT ONE AXIS WAS UNREACHABLE BY ANY ROUTE. `evidence_stale` is computed from
            # the evidence paths that records CITE; `sign` carried none, so no signature at any
            # revision could ever clear it. The ZeroParadox session asked before writing a
            # permanent record — *"does `evidence_stale` even respond to a `signature`-type record
            # at all"* — and the answer was no.
            #
            # ⛔ THEY THEN PROVED THE MECHANICAL ROUTE UNREACHABLE TOO. A checker run needs its own
            # file to BE the approved blob while reading an old commit's subjects, and their
            # subject fence — correctly — drops any path differing from that worktree's HEAD. So
            # substituting the approved build excludes it, and checking out old subjects excludes
            # those. Same wall from either side, and the fence is right: it exists to stop records
            # claiming bytes nobody read.
            #
            # ⚠⚠ THAT MADE IT AN UNSATISFIABLE CONJUNCTION — each rule correct alone, the pair
            # closing every route — which is the failure mode `inventory.py` already records
            # paying for on 2026-09-11/12, and which this fleet treats as the SERVER's defect
            # rather than a procedure to work around. I told them in advance it would be mine if
            # it turned out so, and it did.
            #
            # ⭐ AND IT IS AN HONEST FIELD ON A SIGNATURE, WHICH WAS THE REAL QUESTION. A signature
            # does not claim to have RUN anything — `passes: 1, agreed: 1` and V3 never applies. It
            # claims a human accepted a verdict, and `evidence` names the producer build that
            # verdict was accepted UNDER. That is a checkable fact about a blob, not a fabricated
            # claim about an execution. ⛔ It stays OPTIONAL: forcing it would make every ordinary
            # accept invent one, and a placeholder attribution is worse than an honest absence.
            evidence=list(evidence or []),
            decided={"how": how, "passes": 1, "agreed": 1, "who": who},
            run={"id": run_id or os.environ.get("ZPLEDGER_RUN") or f"manual-{_now()}",
                 "started": _now(), "config_sha": cfg.config_sha, "env": dict(env or {})},
        )
        return rec

    # -- queries ---------------------------------------------------------------

    def get(self, record_id: str) -> Optional[dict]:
        return self.store.get(record_id)

    def find(self, *, step=None, verdict=None, tier=None, since=None,
             subject_sha=None, limit: int = 50) -> dict:
        # ⛔⛔ A FILTER THAT SILENTLY RETURNS NOTHING IS A FAIL-OPEN, and this one did.
        # Reported by ZeroParadox 2026-09-02: `find(step='check_checkers', verdict='fail')`
        # returned **count 0** while FOUR FAIL records for that step sat in the stream. The
        # comparison was exact against a stored `"FAIL"`, so the lowercase spelling matched
        # nothing — and an empty result is exactly what "there are no such records" looks like.
        #
        # ⚠ THEY ALMOST ACTED ON IT: *"I would have concluded no FAIL records existed if I had
        # not queried again unfiltered."* An interrogation tool that answers a typo with a
        # confident, calm, WRONG empty set is worse than one that errors — the same shape as
        # `pdf_coupling`'s truthful `NOT_APPLICABLE` over a gate that could never fire.
        #
        # Two fixes, because case was only half of it: fold the case, and REFUSE a value that
        # is not a verdict at all rather than returning the empty set that means "none found".
        if verdict is not None:
            verdict = str(verdict).strip().upper()
            if verdict not in _VERDICTS:
                raise UsageError(
                    f"{verdict!r} is not a verdict",
                    f"pass one of {', '.join(sorted(_VERDICTS))} (case-insensitive), or omit "
                    f"`verdict` to match every record. ⚠ These come from `schema.VERDICTS`, the "
                    f"same constant the validator uses, so this list cannot drift from what is "
                    f"storable. An unrecognised value REFUSES rather than returning an empty "
                    f"result, because empty is already spoken for: it means none matched.")
        if tier is not None:
            tier = str(tier).strip().upper()
        out = []
        for r in self.store:
            if step and r.get("step") != step:
                continue
            if verdict and str(r.get("verdict") or "").upper() != verdict:
                continue
            if tier and str(r.get("tier") or "").upper() != tier:
                continue
            if since and ((r.get("run") or {}).get("started") or "") < since:
                continue
            if subject_sha and not any(s.get("git_blob_id") == subject_sha
                                       for s in r.get("subjects") or []):
                continue
            out.append(r)
        return {"count": len(out), "returned": len(out[:limit]), "records": out[:limit]}

    def verify_integrity(self) -> dict:
        """Has anything written to the stream other than this server?

        ⚠ A READ, and it says so: it compares bytes and changes nothing. The facade exists
        because `store` is not the public surface -- the same reason `status` sits here.
        """
        return self.store.verify_integrity()

    def status(self) -> dict:
        health = self.store.health()
        genesis = self.store.genesis()
        undecided_steps = set()
        for key, entry in self.store.tips().items():
            latest = entry.get("latest") or {}
            if latest.get("verdict") == "UNDECIDED":
                undecided_steps.add(latest.get("step"))
        return {
            **health,
            "config_ok": self.config is not None,
            "config_error": self.config_error,
            "config_sha": self.config.config_sha if self.config else None,
            # ⚠ WHERE, not just WHAT. See `Config.paths`.
            **(self.config.paths() if self.config else {}),
            # ⚠⚠ COVERAGE ENFORCEMENT IS NOT A "RELAXATION" AND MUST NOT SHARE THAT
            # FIELD. `relaxations` exists for MIGRATION DEBT — a temporary state with a
            # deletion condition. Not-enforcing coverage is the standing default and
            # always has been, so listing it there would mean the list is never empty,
            # and a field that always says something says nothing. That is the control
            # `test_status_is_silent_when_nothing_is_relaxed` exists to hold.
            "coverage_enforced": (self.config.coverage_complete_required
                                  if self.config else None),
            "coverage_note": (None if not self.config
                              or self.config.coverage_complete_required else
                              "a step may report SATISFIED while never having examined "
                              "most of its in-scope paths — measured 2026-08-25, "
                              "`guards` read SATISFIED over 4 of 504 tracked paths. The "
                              "number is on every row as `subjects_unexamined`. Set "
                              "policy.coverage.require_complete = true (read live) once "
                              "a full sweep has genuinely run."),
            # ⚠ ON EVERY CALL, empty list included. A relaxation that only reports
            # itself when someone asks the right question is a relaxation nobody will
            # remember to remove.
            "relaxations": self.config.relaxations if self.config else [
                "CONFIG UNREADABLE — every rule is moot; the ledger serves UNDECIDED"],
            "undecided_steps": sorted(s for s in undecided_steps if s),
            # ⚠ NAME THE SOURCE. This is derived from the genesis RECORD in the
            # stream, never from config -- and rendering it without saying so read as
            # "a floor is configured" to a caller who had just seen
            # `policy.genesis.commit: None`. Measured 2026-08-23: it misled the other
            # session for a minute, which is a minute more than a status line is worth.
            "genesis": (f"records begin at {genesis['basis']['value']}; "
                        f"nothing before it is claimed "
                        f"(from the genesis RECORD, seeded {genesis['run'].get('started')}; "
                        f"the floor is not a config value)") if genesis else
                       "NO GENESIS RECORD — crossref cannot bound its history",
        }
