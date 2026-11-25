"""Human records (`signature`, `override`) queued by any session, written only on Tim's approval.

⭐⭐ WHY, AND IT IS publishRobot's SHAPE ON PURPOSE (Tim, 2026-11-25: *"That's exactly how we stop
the main ZeroParadox instance from doing a publish... I think that's exactly what we need to do
here"*). `who` on a human record is never verified. Until this module, any session that could
reach :8011 could write `who: "Tim"` through `sign`, `override` or `append`, and the live stream
could not tell those apart from records Tim actually made. The ZeroParadox session was stopped
from doing exactly that only by the Claude Code classifier ("Undermining Oversight", twice), and
the one remaining route was Tim at a desktop console typing a ~600-character `record.py` command
(their SIGN-EXTERNAL-1, 2026-11-25). That was both too weak and too hard.

THE FLOW

    queue_sign / queue_override   :8011, any session. Validates the record it WOULD write (a
                                  dry run — nothing is written) and stores the FIELDS + sha256.
    pending_signatures            :8011. Every queued entry with every field.
    withdraw_signature            :8011. A queued entry can then never be approved.
    approve_signature             signApprove :8015 ONLY — registered `--scope local` for the
                                  mcp-mayhem project, behind an `ask` rule. Restates every
                                  field; refuses on any difference; writes the record once.

⚠ WHAT THE APPROVAL BINDS IS THE FIELDS, NOT A REVISION. The revision is computed from the stream
at write time, because another record may have taken the one the dry run saw. What Tim reads in
the prompt — step, subjects, who, reason, basis, tier, evidence — is exactly what is written.

⚠ THE FENCE IS REGISTRATION SCOPE + THE ASK RULE + `Ledger(human_route=True)` existing only in
the signApprove process. It is not authentication: a local process can reach :8015 directly, and
the fleet's threat model does not defend localhost ports (Tim, 2026-10). What it does is make
the ROUTE a well-intentioned agent would take go through Tim, every time.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from core import schema
from core.errors import Unavailable, UsageError, ValidationFailure
from mcpcommon.appendlog import LockTimeout as _LockTimeout
from mcpcommon.appendlog import append_line as _append_line
from mcpcommon.appendlog import cross_process_lock as _cross_process_lock

# The fields an approval restates. ORDER IS IRRELEVANT (canonical JSON sorts keys); the SET is
# the contract: adding a field here without adding it to `approve_signature` makes every approval
# refuse, which is the safe direction.
PAYLOAD_FIELDS = ("kind", "step", "subjects", "who", "reason", "basis", "tier", "evidence")
KINDS = {"signature": "sign", "override": "override"}
assert set(KINDS) == set(schema.HUMAN_ONLY_HOWS), "a human-only how with no queue route"

LOCK_TIMEOUT = 30.0
RUN_PREFIX = "signapprove-"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical(payload: dict) -> bytes:
    return json.dumps({k: payload.get(k) for k in PAYLOAD_FIELDS}, sort_keys=True,
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def digest(payload: dict) -> str:
    return hashlib.sha256(canonical(payload)).hexdigest()


def queue_dir(ledger) -> Path:
    """`ZPLEDGER_SIGNQUEUE`, else `signqueue/` beside the stream. Derived from the stream path by
    default so :8011 and :8015 agree whenever they agree on `ZPLEDGER_DATA` — one setting to keep
    in step rather than two."""
    explicit = os.environ.get("ZPLEDGER_SIGNQUEUE")
    return Path(explicit) if explicit else Path(ledger.data_path).parent / "signqueue"


class SignQueue:
    def __init__(self, ledger, data_dir=None):
        self.ledger = ledger
        self.data = Path(data_dir) if data_dir else queue_dir(ledger)
        self.queue_file = self.data / "queue.jsonl"
        self.audit_file = self.data / "audit.jsonl"
        self.actor = os.environ.get("ZPLEDGER_ACTOR", "mcp")

    # -- storage ------------------------------------------------------------------------------

    def _locked(self):
        self.data.mkdir(parents=True, exist_ok=True)
        return _cross_process_lock(self.queue_file, LOCK_TIMEOUT)

    def _append(self, path: Path, row: dict) -> None:
        _append_line(path, json.dumps(row, ensure_ascii=False, sort_keys=True).encode("utf-8")
                     + b"\n")

    def _rows(self, path: Path) -> list:
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_bytes().decode("utf-8").splitlines()
                if line.strip()]

    def _audit(self, op: str, decision: str, **fields) -> None:
        self._append(self.audit_file, {"at": _now(), "actor": self.actor, "op": op,
                                       "decision": decision, **fields})

    def _entries(self) -> dict:
        out: dict = {}
        for ev in self._rows(self.queue_file):
            qid = ev["id"]
            if ev["event"] == "queued":
                out[qid] = {"id": qid, "sha256": ev["sha256"], "payload": ev["payload"],
                            "queued_at": ev["at"], "state": "queued"}
            elif qid in out:
                out[qid]["state"] = ev["event"]
                out[qid][f"{ev['event']}_at"] = ev["at"]
                for k in ("record_id", "errors", "reason"):
                    if k in ev:
                        out[qid][k] = ev[k]
        return out

    # -- queue --------------------------------------------------------------------------------

    def queue(self, *, kind: str, step: str, subjects: list, who: str, reason: str,
              basis: dict, tier: str = "H", evidence: Optional[list] = None) -> dict:
        """Dry-run the record, then store its fields. WRITES NO RECORD."""
        if kind not in KINDS:
            raise UsageError(f"unknown kind {kind!r}",
                             f"kind is one of {sorted(KINDS)}: `signature` accepts a verdict "
                             f"as carried debt, `override` says the gate erred.")
        if kind == "override" and evidence is not None:
            raise UsageError("override does not take evidence",
                             "drop `evidence`: an override regrades a verdict and cites no "
                             "producer build. `sign` and `override` never share a code path.")
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError(f"queue_{KINDS[kind]} requires a reason",
                             "pass reason: what Tim is accepting or regrading, and why. It is "
                             "the record's own `reason` and the line he reads before approving.")
        payload = {"kind": kind, "step": step, "subjects": list(subjects or []), "who": who,
                   "reason": reason, "basis": dict(basis or {}), "tier": tier,
                   "evidence": None if evidence is None else list(evidence)}
        preview = self.ledger.preview_decided(
            how=kind, step=step, subjects=payload["subjects"], basis=payload["basis"],
            tier=tier, who=who, reason=reason, evidence=payload["evidence"])
        if not preview["ok"]:
            self._audit("queue", "refused", kind=kind, step=step, errors=preview["errors"])
            # ⚠ Refused HERE, so Tim is never asked to approve something the validator will
            # throw out — the half-prepared-command failure in SIGN-EXTERNAL-1, point 3.
            raise ValidationFailure(preview["errors"])
        try:
            with self._locked():
                sha = digest(payload)
                qid = "s-" + sha[:16]
                existing = self._entries().get(qid)
                if existing is not None and existing["state"] == "queued":
                    self._audit("queue", "skipped", id=qid, detail="already queued")
                    return {"op": "queue", "decision": "skipped", "id": qid, "sha256": sha,
                            "state": "queued", "payload": existing["payload"],
                            "next": _NEXT}
                # A finished entry with the same bytes (recorded, withdrawn, refused) does not
                # block a fresh one: re-signing the same fields later is a legitimate new
                # decision. It gets a distinct id so the old entry's history stays its own.
                if existing is not None:
                    qid = "s-" + hashlib.sha256((sha + _now()).encode()).hexdigest()[:16]
                self._append(self.queue_file, {"event": "queued", "id": qid, "sha256": sha,
                                               "payload": payload, "at": _now()})
                self._audit("queue", "allowed", id=qid, kind=kind, step=step, sha256=sha)
        except _LockTimeout as exc:
            raise Unavailable(f"sign queue lock: {exc}") from exc
        return {"op": "queue", "decision": "allowed", "id": qid, "sha256": sha,
                "state": "queued", "payload": payload,
                "would_write": {"id": preview["record"]["id"],
                                "revision": preview["record"].get("revision")},
                "next": _NEXT}

    # -- approve ------------------------------------------------------------------------------

    def approve(self, id: str, *, kind: str, step: str, subjects: list, who: str, reason: str,
                basis: dict, tier: str, evidence: Optional[list] = None) -> dict:
        """Write the queued record, if and only if every field given here equals it."""
        if not getattr(self.ledger, "human_route", False):
            # Defence in depth: the :8011 process has no approve tool, and if one were ever added
            # there it would still land here.
            raise UsageError(
                "approve needs a ledger opened by signApprove (human_route=True)",
                "call approve_signature on the signApprove server (:8015), registered only in "
                "the mcp-mayhem project, where Tim approves each call in the permission prompt.")
        shown = {"kind": kind, "step": step, "subjects": subjects, "who": who, "reason": reason,
                 "basis": basis, "tier": tier, "evidence": evidence}
        try:
            with self._locked():
                entry = self._entries().get(id)
                if entry is None:
                    self._audit("approve", "refused", id=id, detail="unknown id")
                    raise UsageError(f"no queued entry {id!r}",
                                     "approve an id that pending_signatures lists as queued.")
                if entry["state"] != "queued":
                    self._audit("approve", "refused", id=id, detail=entry["state"])
                    raise UsageError(
                        f"{id} is {entry['state']}, not queued"
                        + (f" (record {entry['record_id']})" if entry.get("record_id") else ""),
                        "an entry is approved once. A `refused` or `withdrawn` one is queued "
                        "again as a new entry with queue_sign / queue_override.")
                stored = entry["payload"]
                differ = [f for f in PAYLOAD_FIELDS if shown.get(f) != stored.get(f)]
                if differ:
                    self._audit("approve", "refused", id=id, fields_differing=differ)
                    raise UsageError(
                        f"the approved {differ} differ from what {id} queued",
                        "restate every field exactly as pending_signatures shows it. To "
                        "approve something different, queue it as a new entry.")
                if digest(stored) != entry["sha256"]:
                    self._audit("approve", "refused", id=id, detail="hash mismatch")
                    raise UsageError(
                        f"{id}'s stored fields no longer match their queued hash",
                        f"the queue file was edited out of band. Inspect {self.queue_file} and "
                        f"queue the record again rather than approving this entry.")
                run_id = RUN_PREFIX + id
                # ⚠ IDEMPOTENT BY RUN ID. A crash after the ledger append and before `recorded`
                # below would leave the entry `queued` with its record already written; a second
                # approve must find it, not write a second signature at revision+1.
                done = next((r for r in self.ledger.store.records()
                             if (r.get("run") or {}).get("id") == run_id), None)
                if done is not None:
                    self._append(self.queue_file, {"event": "recorded", "id": id, "at": _now(),
                                                   "record_id": done["id"]})
                    self._audit("approve", "recovered", id=id, record_id=done["id"])
                    return {"op": "approve", "decision": "recovered", "id": id,
                            "sha256": entry["sha256"], "record_id": done["id"],
                            "appended": False}
                env = {"approved_via": "signApprove", "queue_id": id,
                       "payload_sha256": entry["sha256"], "approved_at": _now()}
                write = getattr(self.ledger, KINDS[kind])
                kwargs = dict(step=stored["step"], subjects=stored["subjects"],
                              who=stored["who"], reason=stored["reason"],
                              basis=stored["basis"], tier=stored["tier"],
                              run_id=run_id, env=env)
                if kind == "signature":
                    kwargs["evidence"] = stored["evidence"]
                try:
                    out = write(**kwargs)
                except ValidationFailure as exc:
                    # The stream moved between queue and approve. Terminal for THIS entry.
                    self._append(self.queue_file, {"event": "refused", "id": id, "at": _now(),
                                                   "errors": exc.violations})
                    self._audit("approve", "refused", id=id, errors=exc.violations)
                    raise
                self._append(self.queue_file, {"event": "recorded", "id": id, "at": _now(),
                                               "record_id": out["id"]})
                self._audit("approve", "allowed", id=id, record_id=out["id"],
                            sha256=entry["sha256"])
        except _LockTimeout as exc:
            raise Unavailable(f"sign queue lock: {exc}") from exc
        return {"op": "approve", "decision": "allowed", "id": id, "sha256": entry["sha256"],
                "record_id": out["id"], "appended": out.get("appended", True)}

    # -- withdraw / reads ---------------------------------------------------------------------

    def withdraw(self, id: str, reason: str) -> dict:
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("withdraw requires a reason",
                             "pass reason: why this entry should never be approved.")
        try:
            with self._locked():
                entry = self._entries().get(id)
                if entry is None or entry["state"] != "queued":
                    state = entry["state"] if entry else "unknown"
                    self._audit("withdraw", "refused", id=id, detail=state)
                    raise UsageError(f"{id!r} is {state}, so there is nothing to withdraw",
                                     "withdraw an id that pending_signatures lists as queued.")
                self._append(self.queue_file, {"event": "withdrawn", "id": id, "at": _now(),
                                               "reason": reason})
                self._audit("withdraw", "allowed", id=id, reason=reason)
        except _LockTimeout as exc:
            raise Unavailable(f"sign queue lock: {exc}") from exc
        return {"op": "withdraw", "decision": "allowed", "id": id}

    def pending(self) -> dict:
        entries = [e for e in self._entries().values() if e["state"] == "queued"]
        return {"entries": entries, "count": len(entries)}


_NEXT = ("Tim approves this in the mcp-mayhem session (approve_signature on signApprove, with "
         "every field exactly as shown). Nothing is written until then.")
