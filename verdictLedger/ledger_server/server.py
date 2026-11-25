"""FastMCP server exposing verdictLedger over streamable HTTP.

Run:
    ZPLEDGER_DATA=... python -m ledger_server.server
    # ZPLEDGER_HOST (127.0.0.1), ZPLEDGER_PORT (8011), ZPLEDGER_ACTOR (mcp),
    # ZPLEDGER_REPO, ZPLEDGER_POLICY, ZPLEDGER_REQUIRED, ZPLEDGER_GITOPS

⚠⚠ THE MODULE PATH `ledger_server` IS LOAD-BEARING — never `mcp_server` (sjv),
never `gitrobot_server` (gitRobot). The supervisor identifies a running server by
process name plus a command-line substring, with no working-directory or port
filter, AND a repair force-kills every machine-wide match. A shared module path is
not merely ambiguous, it is actively collateral-killing.

⚠⚠ EVERY TOOL IS ASYNC AND OFFLOADS TO A WORKER THREAD. FastMCP calls a
synchronous tool function directly on the event loop, so any blocking work stalls
the whole server including the health endpoint the supervisor polls every 30s.
Measured on gitRobot 2026-08-22: a long call got the server declared Down and
killed mid-run, losing both the result and its audit trail. `signals`, `coverage`
and `crossref` all scan the whole stream and grow. A test asserts every REGISTERED
tool is a coroutine so this cannot regress.

⚠ THIS SERVER IS A MANDATORY DEPENDENCY OF EVERY COMMIT AND PUSH. When it is down,
nothing lands — intentional, not a fault. The remedy for a dead server is to start
it, not to add a bypass.
"""

from __future__ import annotations

import functools
import os
import sys
from pathlib import Path
from typing import Any, Optional

import anyio.to_thread

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

# ⚠ The repo root, so `mcpcommon` resolves. The supervisor starts this server with the
# SERVER directory on sys.path (that is what makes `from core import ...` work), and the
# repo root is not on it. Derived from __file__ rather than the cwd, because the cwd is
# the supervisor's choice and has changed before.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from ledger_server.inputs import Basis as BasisIn, Record as RecordIn  # noqa: E402
from ledger_server.results import (  # noqa: E402
    AppendResult, CanPushResult, OwedResult, CoverageGapResult, CoverageResult, CrossrefResult,
    FindResult, GenesisResult, GetResult, HealPlanResult, InventoryResult,
    PolicyResult, ProgressResult, RenderResult, RequirementsResult, SignalsResult,
    SignPendingResult, SignQueueResult, SignWithdrawResult,
    StatusResult, ValidateResult, VerifyIntegrityResult, VocabularyResult)

from core import canpush as canpush_mod
from core import crossref as crossref_mod
from core import inventory as inventory_mod
from core import render as render_mod
from core import signals as signals_mod
# ⛔ `UsageError` IS IMPORTED AT MODULE LEVEL BECAUSE AN ERROR PATH MAY NOT DEPEND ON A LOCAL
# IMPORT SOMEONE ELSE MADE. Measured 2026-09-18 by ZeroParadox: `vocabulary(name=<anything
# unpublished>)` answered `error_type: "unhandled"` with `NameError: 'UsageError' is not
# defined` — the refusal branch referenced a name three other functions imported inside
# themselves and this one did not. ⚠ An ordinary caller mistake rendering as `unhandled` is by
# this fleet's own vocabulary a defect: `usage` is TERMINAL and tells the caller to fix the
# call, `unhandled` says the server broke. The handler was written and never executed.
from core.errors import LedgerError, UsageError, ValidationFailure
from core.ledger import Ledger
from core.signqueue import SignQueue

ACTOR = os.environ.get("ZPLEDGER_ACTOR", "mcp")
REPO = os.environ.get("ZPLEDGER_REPO", r"C:\Workspace\ZeroParadox")

mcp = FastMCP(
    "verdictLedger",
    instructions="""Append-only verdict stream. It answers one question: may this action
proceed, and on what evidence.

START HERE: status() for health, then gitRobot admission(action='push') for the set the
next call needs, then progress(action='push', ref=..., admission=[...]) which answers 'can I
proceed' in ~4KB. can_push(rev_range=..., admission=[...]) is the gate answer. Reach for
inventory(action='push', ref=...) only when you need FULL per-step detail: it is ~58KB, and it ANSWERS UNGATED
while the cheap tools refuse without an admission set - which is why agents take it by
accident.

THE FIVE THAT MATTER: status - inventory - can_push - append - validate.

HUMAN RECORDS (decided.how 'signature' or 'override') ARE NOT WRITTEN HERE: sign, override
and append all refuse them. Queue the fields with queue_sign or queue_override; Tim approves
the exact bytes from the mcp-mayhem session, and only then is the record written.

THE MISTAKE THAT WILL BITE YOU: the ADMISSION SET is gitRobot's, not this ledger's. Call
gitRobot requirements(action='push'|'commit'|'tag') and pass the result as admission=[...].
Omitting it does not default to "everything" - it is a distinct state that must never read
as satisfied. Asking the wrong server has already produced a wrong report.

TWO SHAPES TO EXPECT: a success carries ok:true plus structuredContent. A REFUSAL carries
isError:true and a JSON body with error_type, and NO structuredContent - do not read results
off a refusal, you will get an empty list that looks like success.

A verdict binds (step, path, git_blob_id). Content is the claim; where you stood when you
looked is not part of it.

OBSERVED 2026-09-09, 6-for-6 across three servers: after this server RESTARTS, the first
call on a connection that predates the restart fails with a bare transport error and NO
body - retry once and the second call succeeds. Isolated by an accidental control in one
batch: the server whose connection had already been re-established succeeded on its first
read; the two that were stale failed. The only variable that differed was connection age.

This is a DATED OBSERVATION ABOUT CLIENT BEHAVIOUR, not a guarantee. Neither this server
nor its author owns the client, and a client change could end it without notice. It is
written here rather than in the error payload because the payload IS classified -
error_type unavailable, retryable true - and at least one MCP client discards it and
surfaces only "Connection closed".""",
    host=os.environ.get("ZPLEDGER_HOST", "127.0.0.1"),
    port=int(os.environ.get("ZPLEDGER_PORT", "8011")),
)

# ⚠ AFTER the constructor: FastMCP registers its own call_tool handler there, and this
# replaces it so a refusal sets `isError` while the body stays pure JSON.
_install_is_error(mcp)
# Resources get the same classification the tool path has had since the ledger was
# built: a failure says whether retrying could ever help. Found missing 2026-09-08.
install_resource_classification(mcp)


def _ledger() -> Ledger:
    # Fresh per call so config edits take effect without a restart — that is the
    # behavioural proof that thresholds are data rather than constants.
    return Ledger()


async def _guard(fn, *args, **kwargs) -> dict:
    try:
        return {"ok": True, **await anyio.to_thread.run_sync(
            functools.partial(fn, *args, **kwargs))}
    except ValidationFailure as exc:
        # ⚠ Typed distinctly from every other failure. A caller must never confuse
        # "rejected" with "unavailable" — one is terminal, the other is retryable,
        # and conflating them is how a rule gets retried past.
        return {"ok": False, "error_type": "validation", "errors": exc.violations,
                "error": str(exc)}
    except LedgerError as exc:
        return {"ok": False, "error_type": exc.error_type, "error": str(exc)}


def _files(ref: str) -> dict:
    """path -> GIT BLOB ID for the content being promoted.

    ⚠⚠ THE BLOB IS NOT IN THE SAME FIELD IN THE TWO COMMANDS, AND READING IT FROM THE
    WRONG ONE COST THE ENTIRE STAGED BASIS.

        git ls-files -s   ->  <mode> <blob> <stage> TAB <path>     blob is field 1
        git ls-tree  -r   ->  <mode> blob  <sha>    TAB <path>     sha  is field 2

    This took field 2 for BOTH. For `ls-tree` that is the sha and correct; for
    `ls-files` it is the STAGE, which is `0` on every unconflicted entry. So
    `ref="staged"` returned {path: "0"} for all 503 tracked files, no subject could
    ever match one, and EVERY key at the staged basis read STALE or MISSING for ever.

    ⚠ IT FAILED CLOSED, WHICH IS WHY IT SURVIVED. `complete` requires stale == 0, so
    actions were refused rather than admitted — and an unsatisfiable gate and a
    correctly-blocking gate look identical from outside. Found 2026-08-25 only because
    a `pdf_coupling` PASS whose 40 subjects matched the index EXACTLY still reported
    `STALE, covered 0`.

    ⚠⚠ THE MIRROR DEFECT, THREE IMPLEMENTATIONS DEEP. `client/record.py` parses
    `ls-files -s` with field 1 (right); gitRobot's `_blobs` takes the field as a
    parameter and names the difference (right); this took field 2 (wrong). And the
    unit tests never reached it: every inventory test passes a `files` dict in
    directly, so the one function that builds that dict in production had no coverage
    at all.
    """
    import subprocess
    from core.errors import Unavailable
    # ⭐⭐ ASK GIT FOR THE FIELD BY NAME. `--format` (ls-tree 2.36, ls-files 2.38)
    # makes both commands print the SAME two columns, so there is no field to count
    # and no per-command layout to remember. That is what actually removes the class:
    # `%(objectname)` cannot accidentally be the stage.
    #
    # ⚠ STILL THE GIT BINARY, ON PURPOSE. A native binding (libgit2) would remove the
    # parse too, and would introduce something worse in exchange: it REIMPLEMENTS git,
    # and this comparison is only meaningful if the id equals what `git add` actually
    # wrote. Filters are live here — ZeroParadox's .gitattributes mandates LF for
    # *.json, and CRLF moved `policy_sha` on 2026-08-25 — so a binding that computed a
    # filtered blob even slightly differently would produce records that append
    # cleanly and read STALE for ever. That is the 2026-08-23 sha256 defect again,
    # subtler and harder to find. `client/record.py` already refuses to hash files
    # itself for exactly this reason.
    staged = (ref == "staged")
    fmt = "--format=%(objectname)%x09%(path)"
    args = (["ls-files", fmt] if staged else ["ls-tree", "-r", ref, fmt])
    proc = subprocess.run(["git", *args], cwd=REPO, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    # ⚠⚠ AN UNSUPPORTED `--format` PRINTS `fatal:` TO STDERR AND NOTHING TO STDOUT,
    # which would yield {} — every key MISSING, the whole gate unsatisfiable, and
    # fail-closed in the way that hides. Exactly how the stage-column bug survived.
    # Refuse loudly instead of returning an empty world.
    if proc.returncode != 0 or not proc.stdout.strip():
        raise Unavailable(
            f"git {' '.join(args[:2])} produced nothing for ref {ref!r} in {REPO}: "
            f"{(proc.stderr or '').strip()[:200]}. `--format` needs git >= 2.38 "
            f"(ls-files) / 2.36 (ls-tree). An empty file list is NOT served as an "
            f"empty repository — every key would read MISSING and the gate would be "
            f"unsatisfiable rather than merely blocking.")
    out = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        blob, path = line.split("\t", 1)
        out[path.strip()] = blob.strip()
    return out


# -- writes -------------------------------------------------------------------


def _as_record(record) -> dict:
    """The declared shape back to the dict the ledger judges.

    ⚠⚠ `exclude_unset=True` IS LOAD-BEARING. Dumping with defaults would hand the ledger
    `subjects: []`, `revision: 0` and friends for keys the CALLER NEVER SENT — so a record
    that omitted a field would become one that asserted an empty value for it. `_prepare`
    already fills structural blanks, and `payload()` compares records to tell a dedupe from a
    V11 conflict; inventing sent-ness here would make two different facts compare equal.

    ⚠ `by_alias=True` restores `schema`, which is `schema_` on the model because the name
    collides with pydantic's own attribute. A `UserWarning` about that shadowing is already
    on every import of `results.py`.

    ⚠ Extras survive: the model allows them so V7 can refuse unknown top-level keys BY NAME
    rather than the schema rejecting them anonymously.
    """
    if isinstance(record, dict):
        return record
    return record.model_dump(by_alias=True, exclude_unset=True)


@mcp.tool(title='Append a verdict',
          annotations=ToolAnnotations(title='Append a verdict', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def append(record: RecordIn) -> AppendResult:
    """Append one verdict. Validated against V1-V23; REFUSES anything short.

    ⚠ THIS DOCSTRING IS THE WRITING GUIDE. `client/record.py` carries the same advice
    for callers that import it, and an agent calling this tool directly never sees
    that file — which is how a correct emitter came to be written against half the
    contract. If you are about to hand-build a record, read to the end.

    THE KEY IS `step@basis#revision`. Nothing else. An identical record at an
    occupied key dedupes and returns `appended: false`; a DIFFERENT one at the same
    key is refused by V11 as a conflict, naming the field that moved.

    HOW TO PICK `decided.how` — this is the field agents get wrong:

      mechanical  a computation ran. REQUIRES `evidence` on a PASS (V16): the checker
                  module's {path, git_blob_id}. Editing that module then stales the
                  key, which is the point.
      delegated   ONE agent round under a named brief. REQUIRES `who` (the gate) and,
                  on a PASS, `evidence` naming the BRIEF. tier must be "A". This is
                  the route for a review gate (V17).
      agreement   a UNANIMOUS round: V3 wants `agreed == passes >= policy.min_passes`.
                  ONE record carries the whole round; do NOT write one per pass.
                  ⚠ THIS LINE SAID "a real panel" UNTIL 2026-09-27 AND THAT WORDING SENT A
                  READER THE WRONG WAY — it is the shape for a round that agreed
                  UNANIMOUSLY, and a 2-of-3 panel is refused here. Use `panel`.
      panel       N readers ran INDEPENDENTLY and a stated THRESHOLD agreed. REQUIRES
                  `decided.threshold` (the threshold that APPLIED, on the record so a
                  later policy edit cannot re-interpret a stored verdict), `who` (which
                  panel), `passes >= threshold`, `agreed <= passes`, and on a PASS both
                  `agreed >= threshold` and `evidence` naming the BRIEF (V23).
                  ⭐ A SPLIT BELOW THRESHOLD IS NOT A DEAD END: record UNDECIDED with
                  `failing` naming the disputed subset, which blocks, and a human may
                  then accept it with `sign(who=…)`. Do NOT re-run until uniform — that
                  re-rolls until the dissenter disappears.
                  ⛔ AND THE DISSENT IS PROTECTED BY V18, NOT BY THE TALLY: only
                  `ordinary` may appear in `outstanding` on a PASS, so a reader grading
                  BEDROCK or BLOCKING makes a passing record UNREPRESENTABLE however the
                  vote fell. The threshold only ever decides ordinary matters.
                  ⚠ That holds only if findings UNION across readers and only the
                  VERDICT is voted. This server cannot check that — it sees what the
                  record carries, never how many readers found what.
      signature   a HUMAN accepted a verdict the round did not produce. `who` is a
                  person (V5). Never an agent's name — `delegated` is for that.
      override    a REGRADE: "the gate erred". V12 forbids overriding your own prior
                  decision on a key without unanimity.

    ⭐⭐ SPLIT A MIXED ROUND. A step that examined forty files and failed on one emits
    a PASS over the thirty-nine and a FAIL over the one — that is what keeps coverage
    exact, and a single FAIL over all forty leaves the thirty-nine with NO passing
    coverage for ever. Both records carry the same basis; the second needs
    `revision: 1`, because `(step, basis, revision)` is unique. Nothing is superseded:
    revision only supersedes WITHIN one content key, and disjoint subject sets never
    collide.

    ⚠ FINDINGS THAT SURVIVE A PASS go in `outstanding` — [{severity, note, path}].
    Only `ordinary` may ride a PASS (V18); bedrock or blocking must FAIL. This is
    STOP-ORDINARY: reviewed, ordinary findings left, loop cap reached, proceed.

    ⚠ `subjects` is WHAT THE VERDICT IS ABOUT, carrying git BLOB IDs — the value
    `git ls-tree` prints, never a content digest of the file. `inputs` is for
    AGGREGATES and holds RECORD KEYS, never blob ids (V4).

    ⚠ `run.id` is required (V9). Export ZPLEDGER_RUN before the run; a hand-run sets
    it exactly the way the pipeline does.

    ⚠ A REFUSAL IS TERMINAL. Do not retry it — fix the record. Retrying a rejected
    record is how a validation rule gets worn down, and the errors list names every
    violation at once so one round trip is enough.

    ⭐⭐ `still_stale` SAYS WHETHER THIS RECORD CLEARED WHAT IT PLAUSIBLY CAME TO CLEAR.
    A record may be perfectly honest and still leave the step STALE — see below. `appended:
    true` means the ledger took it; it has never meant the step went green, and a caller
    reading it that way has lost a round."""
    rec = _as_record(record)
    out = await _guard(_ledger().append, rec)
    # ⛔⛔ THE RECEIPT SAID "recorded PASS" AND A CALLER READ IT AS "THE HEAL WORKED".
    # Tim's ruling 2026-09-25, and the measurement is why this is DISCLOSURE and not a
    # refusal. The consumer healed a stale step and recorded 418 subjects; every blob was
    # genuinely at the ref, `register.md` was not among them, and the step correctly STAYED
    # STALE. **Nothing false entered the ledger and the gate held.** The record was true
    # about 418 paths and silent about a 419th, which with `coverage.require_complete` false
    # is the ordinary shape of most records here.
    #
    # ⚠⚠ SO REFUSING IT WOULD HAVE BEEN WRONG, and that was the original proposal — mine and
    # theirs both. It would reject legitimate partial coverage to catch a reporting failure.
    # The defect was never in the gate; it was in the sentence the caller read afterwards.
    #
    # ⭐ AND THE RECEIPT IS THE POINT OF USE. `heal_plan` already names the stale paths since
    # `db8cadc`, but the failure mode is a caller who believes the heal worked and therefore
    # does not look again. A caveat has to sit where the number is read, not where it can be
    # fetched — the lesson this pair paid for twice this week.
    #
    # ⚠ BEST-EFFORT AND NEVER FATAL. It needs the tree at the record's basis, so it costs one
    # `ls-tree`; if anything about that fails the append still succeeds and `still_stale` is
    # simply absent. A disclosure that can break a write is worse than no disclosure.
    # ⛔⛔ ON THE DEDUPE PATH TOO, AND THE FIRST VERSION MISSED IT. Keyed on `out.get("appended")`
    # it fired only on a fresh write — so a caller RE-APPENDING an identical record got
    # `appended: false` and no word about whether the step was still stale. That is the same
    # failure one door over and arguably worse: a dedupe means "your record was already here
    # and nothing changed", which is exactly what a caller retrying a heal that does not work
    # keeps receiving. Found 2026-09-25 when the consumer asked for a call that surfaces this
    # field WITHOUT writing a record, and the honest answer was that none existed.
    #
    # ⚠ `"appended" in out` rather than its truth: the call reached a decision about storage.
    # A REFUSAL never gets here — `_guard` returns `ok: false` with no `appended` key — and a
    # refused record must not be told anything about staleness, because nothing was stored and
    # the claim was rejected.
    #
    # ⭐ It also means a dedupe is a WRITE-FREE way to ask "is this step clear at this basis",
    # which is a legitimate read the surface did not previously offer.
    try:
        if "appended" in out:
            out["still_stale"] = await anyio.to_thread.run_sync(
                functools.partial(_still_stale_after, rec))
    except Exception:                                                   # noqa: BLE001
        pass
    return out


def _still_stale_after(rec: dict) -> dict:
    """Which paths this record's step still has unjudged at the basis it names.

    ⚠ Computed from the SAME index and scope the inventory uses, so the receipt and a later
    `heal_plan` cannot disagree — two answers to one question is the defect this file exists
    to remove, and a receipt that contradicted the plan would be a new instance of it.
    """
    led = _ledger()
    step = rec.get("step") or ""
    basis = ((rec.get("basis") or {}).get("value") or "")
    if not (step and basis):
        return {"checked": False, "why": "the record names no step or no basis"}
    files = canpush_mod._files_at(REPO, basis)
    inv = inventory_mod.build(config=led.config, records=led.store.records(),
                              action="commit", files=files, ref=basis,
                              admission=[step], repo=REPO)
    row = next((r for r in inv["rows"] if r.get("step") == step), None)
    if row is None:
        return {"checked": False, "why": f"{step} is not registered, so nothing is claimed"}
    paths = row.get("stale_paths") or []
    return {
        "checked": True,
        "status": row.get("status"),
        "cleared": row.get("status") == "SATISFIED",
        "paths": paths,
        "count": len(paths),
        "note": (
            f"⛔ THIS RECORD DID NOT CLEAR THE STEP. {step} is still {row.get('status')} at "
            f"{basis[:12]} with {len(paths)} path(s) unjudged: {', '.join(paths[:5])}"
            f"{' …' if len(paths) > 5 else ''}. ⚠ The record was ACCEPTED and is honest about "
            f"what it covers — `appended: true` is not `cleared`. A checker enumerates the "
            f"tree it lives in, so a run that skips a path by its own config comes back short, "
            f"exits 0, and leaves this row exactly as it was."
            if row.get("status") != "SATISFIED" else
            f"{step} is SATISFIED at {basis[:12]} — this record cleared it."),
    }



def _as_basis(basis) -> dict:
    """The declared basis back to the dict the ledger judges — see `_as_record`.

    ⚠ `exclude_unset=True` for the same reason: `sign` and `override` build a record from
    these fields, and inventing `resolved_from: None` for a caller who never sent it would
    make V1 fire on a key nobody wrote. V1 refuses an UNSTATED resolution deliberately, so
    the difference between "absent" and "explicitly null" is the rule's whole subject.
    """
    if isinstance(basis, dict):
        return basis
    return basis.model_dump(by_alias=True, exclude_unset=True)


@mcp.tool(title='Sign off a verdict',
          annotations=ToolAnnotations(title='Sign off a verdict', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def sign(step: str, subjects: list[dict], who: str, reason: str,
               basis: BasisIn, tier: str = "H",
               evidence: Optional[list[dict]] = None) -> AppendResult:
    """ACCEPT — "you are right, we ship anyway". The FAIL stands as carried debt.

    ⛔⛔ REFUSES ON THIS SERVER SINCE 2026-11-25 — use `queue_sign`, which takes the same
    fields; Tim approves the exact bytes on signApprove and the record is written then.

    `who` is REQUIRED and is NEVER verified. A signature is an ATTRIBUTION, not an
    authentication: it makes a decision attributable after the fact, which is the
    whole and only claim being made.

    ⭐⭐ `evidence` IS OPTIONAL AND EXISTS BECAUSE ONE AXIS WAS OTHERWISE UNREACHABLE. Added
    2026-09-27 on Tim's ruling. `evidence_stale` is computed from the evidence paths a record
    CITES, and `sign` carried none — so no signature, at any revision, could ever clear it. The
    ZeroParadox session asked that exact question before writing a permanent record, and the
    answer was no.

    ⛔ THE MECHANICAL ROUTE WAS ALSO CLOSED, which is what made this the server's defect rather
    than a procedure to work around: a checker must BE the approved producer build while reading an
    older commit's subjects, and their subject fence correctly drops any path differing from that
    worktree's HEAD. Substituting the approved build excludes it; checking out old subjects
    excludes those. An unsatisfiable conjunction of two individually-correct rules — the same shape
    `inventory.py` records paying for on 2026-09-11/12.

    ⚠ WHAT IT DOES AND DOES NOT CLAIM. A signature never asserts an execution — `passes: 1,
    agreed: 1`, and V3 does not apply to it. `evidence` here names the PRODUCER BUILD the verdict
    was accepted under, which is a checkable fact about a blob, not a fabricated claim about
    having run something. ⛔ Pass the APPROVED blob: `inventory` treats an approved build as fresh
    evidence at any ref, deliberately, so citing the blob the registry pins is the point.

    ⚠ It stays OPTIONAL. Requiring it would make every ordinary accept invent one, and a
    placeholder attribution is worse than an honest absence — the same reason `who` is not required
    on a mechanical record."""
    return await _guard(_ledger().sign, step=step, subjects=subjects, who=who,
                        reason=reason, basis=_as_basis(basis), tier=tier,
                        evidence=evidence)


@mcp.tool(title='Regrade a verdict',
          annotations=ToolAnnotations(title='Regrade a verdict', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def override(step: str, subjects: list[dict], who: str, reason: str,
                   basis: BasisIn, tier: str = "H") -> AppendResult:
    """REGRADE — "you are wrong, the gate erred".

    ⛔⛔ REFUSES ON THIS SERVER SINCE 2026-11-25 — use `queue_override`, which takes the same
    fields; Tim approves the exact bytes on signApprove and the record is written then.

    Feeds the OPPOSITE signal to `sign` and shares no code path with it: an accept
    is corpus debt, an override is evidence the STEP is defective.

    ⚠ V12: on a non-signable-class finding, `who` must differ from the signer of
    the revision it replaces — otherwise a finding is sudo-ed away by the person it
    was raised against, which is the one move that could unmake every other rule."""
    return await _guard(_ledger().override, step=step, subjects=subjects, who=who,
                        reason=reason, basis=_as_basis(basis), tier=tier)


# -- ⛔⛔ HUMAN RECORDS ARE QUEUED HERE AND WRITTEN ONLY ON signApprove ---------------------------
# Since 2026-11-25 `sign`, `override` and a human-`how` `append` all REFUSE on this server — the
# :8011 process never opens a `Ledger(human_route=True)`. These three tools are the route: queue
# the exact fields, and Tim approves those bytes on signApprove (:8015), which is registered for
# the mcp-mayhem project only and gated by an `ask` rule. publishRobot's shape, on Tim's ruling.
# `sign` and `override` stay listed so a caller reaching for them gets a refusal naming this
# route rather than "no such tool", which names nothing.

@mcp.tool(title='Queue a signature for approval',
          annotations=ToolAnnotations(title='Queue a signature for approval', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def queue_sign(step: str, subjects: list[dict], who: str, reason: str,
                     basis: BasisIn, tier: str = "H",
                     evidence: Optional[list[dict]] = None) -> SignQueueResult:
    """Queue a human ACCEPT ("we ship anyway") for Tim's approval. WRITES NO RECORD.

    Takes exactly what `sign` takes. Validates the record it would write (a dry run) and
    refuses here if the validator would, so Tim is never asked to approve a record that cannot
    land. Returns the queue `id` and every field; the same fields queued twice return the
    existing entry. Tim approves from the mcp-mayhem session and the record is written then —
    nothing an agent calls writes it. `pending_signatures` lists the queue."""
    return await _guard(SignQueue(_ledger()).queue, kind="signature", step=step,
                        subjects=subjects, who=who, reason=reason, basis=_as_basis(basis),
                        tier=tier, evidence=evidence)


@mcp.tool(title='Queue an override for approval',
          annotations=ToolAnnotations(title='Queue an override for approval', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def queue_override(step: str, subjects: list[dict], who: str, reason: str,
                         basis: BasisIn, tier: str = "H") -> SignQueueResult:
    """Queue a human REGRADE ("the gate erred") for Tim's approval. WRITES NO RECORD.

    Takes exactly what `override` takes, and is a separate tool from `queue_sign` because an
    override feeds the opposite signal. V12 still applies when it is written: `who` must differ
    from whoever signed the revision it replaces."""
    return await _guard(SignQueue(_ledger()).queue, kind="override", step=step,
                        subjects=subjects, who=who, reason=reason, basis=_as_basis(basis),
                        tier=tier)


@mcp.tool(title='Signatures awaiting approval',
          annotations=ToolAnnotations(title='Signatures awaiting approval', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def pending_signatures() -> SignPendingResult:
    """Every queued signature/override with its full fields — what approve_signature must
    restate exactly."""
    return await _guard(SignQueue(_ledger()).pending)


@mcp.tool(title='Withdraw a queued signature',
          annotations=ToolAnnotations(title='Withdraw a queued signature', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def withdraw_signature(id: str, reason: str) -> SignWithdrawResult:
    """Drop a queued signature/override so it can never be approved. Only a `queued` entry can
    be withdrawn; to change the fields, withdraw and queue again."""
    return await _guard(SignQueue(_ledger()).withdraw, id, reason)


@mcp.tool(title='Narrow an indictment',
          annotations=ToolAnnotations(title='Narrow an indictment', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def narrow(record_id: str, failing: list[str],
                 reason: Optional[str] = None) -> AppendResult:
    """⭐⭐ NARROW A WIDE FAIL'S INDICTMENT — the sanctioned correction, no retyping.

    A FAIL's `subjects` say what it EXAMINED; `failing` says what it INDICTS. A step that
    examines forty files and fails on one must emit a PASS over the thirty-nine and a FAIL over
    the one — a single wide FAIL condemns every byte it merely looked at, backwards through
    history, unclearable by any re-run.

    This re-emits the record at `revision + 1` with `failing` set, copying `subjects`,
    `evidence` and `basis` **verbatim from the stored record**. Nothing is edited, nothing is
    withdrawn, and no blob id is retyped into an append-only stream.

    ⚠ IT CAN ONLY NARROW. The verdict stays FAIL and coverage is unchanged. To regrade a FAIL
    into a PASS, use `override` — it requires `who` and feeds the opposite signal on purpose.

    ⚠ `failing` must name at least one real SUBJECT. Entries that are not subjects (a
    `(roster)`-style pseudo-path) are inert for resolution and may ride alongside a real one,
    but a list of only those would exonerate the record rather than narrow it.
    """
    return await _guard(_ledger().narrow, record_id=record_id, failing=failing,
                        reason=reason)


@mcp.tool(title='Seed the genesis floor',
          annotations=ToolAnnotations(title='Seed the genesis floor', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def genesis(commit: str, note: Optional[str] = None) -> GenesisResult:
    """Seed the recording floor: the commit from which crossref claims anything.

    ⚠ A fact about when RECORDING began — never a claim that earlier work was
    verified. Without it every prior commit is a permanent P1 orphan, and a warning
    nobody can act on is one people learn to scroll past."""
    return await _guard(_ledger().seed_genesis, commit, note)


# -- reads --------------------------------------------------------------------

@mcp.tool(title='Preview validation',
          annotations=ToolAnnotations(title='Preview validation', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def validate(record: RecordIn) -> ValidateResult:
    """Schema plus V1-V23. Pure, no write — use it to check a record BEFORE
    appending. Returns {ok, errors[]} with EVERY
    violation, not just the first — one rule per round trip is how a caller gives
    up and works around the thing."""
    return await _guard(_ledger().validate, _as_record(record))


@mcp.tool(title='Get one record',
          annotations=ToolAnnotations(title='Get one record', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def get(id: str) -> GetResult:
    """One record by id."""
    return await _guard(lambda: {"record": _ledger().get(id),
                                 "found": _ledger().get(id) is not None})


@mcp.tool(title='Search records',
          annotations=ToolAnnotations(title='Search records', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def find(step: Optional[str] = None, verdict: Optional[str] = None,
               tier: Optional[str] = None, since: Optional[str] = None,
               subject_sha: Optional[str] = None, limit: int = 50) -> FindResult:
    """Query the stream. `count` is the full match total, `returned` is how many came back.

    ORDERING IS STREAM ORDER - OLDEST FIRST - AND `limit` TAKES THE FIRST N, NOT THE LAST.
    So find(step='editorial', limit=4) against 58 records returns the four from 2026-08-24
    and 08-25, not today's. Measured 2026-09-09 after it cost an outside caller ~20k tokens
    of two-week-old records while answering a question about that morning.

    That is the current behaviour, stated because it is the opposite of the obvious reading
    of a log query. It is NOT being flipped in place: the same call would start returning
    different records to every existing caller, `record.py` included, which is a coordinated
    change and not a quiet improvement. The order is document the ordering (this), then add
    an explicit selector, then move the default.

    Use `since=` to bound the window when you want recent records - it filters before the
    limit applies, so it is the reliable way to ask about today.

    AND IF YOU ARE LOOKING FOR THE RECORD THAT DECIDES AN ACTION, THIS IS THE WRONG TOOL AND
    "MOST RECENT" IS THE WRONG SELECTOR. See `inventory`: the deciding record is the one
    whose BASIS matches the tip's tree, which is not in general the newest one for that step.
    Two readers got that wrong independently within one hour on 2026-09-09, both by taking
    the latest record for a step and reasoning from it."""
    return await _guard(_ledger().find, step=step, verdict=verdict, tier=tier,
                        since=since, subject_sha=subject_sha, limit=limit)


@mcp.tool(title='Render the inventory',
          annotations=ToolAnnotations(title='Render the inventory', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def render(id: str) -> RenderResult:
    """THE single renderer for a human verdict line.

    Everything that prints a verdict calls this — the pre-push echo, the manifest
    rows, the tag message. Two representations written independently is a report
    printing FAIL rows over an exit code of 0."""
    return await _guard(_sync_render, id)


def _sync_render(record_id: str) -> dict:
    rec = _ledger().get(record_id)
    if rec is None:
        return {"line": None, "found": False}
    return {"line": render_mod.render(rec), "found": True}


@mcp.tool(title='Required steps for an action',
          annotations=ToolAnnotations(title='Required steps for an action', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def requirements(action: Optional[str] = None) -> RequirementsResult:
    """THE SINGLE COPY OF THE TYPE REGISTRY — what may be RECORDED. **NOT the admission set.**

    ⚠⚠ THIS DOCSTRING USED TO SAY "gitRobot reads it from here", FULL STOP, AND THAT WAS FALSE
    IN THE HALF THAT MATTERS. gitRobot reads the REGISTRY from here — types, scopes, families,
    rules. It does NOT read the admission set from here; that lives in
    `gitRobot/config/admission.v1.json`, deliberately, so that recording verdicts and deciding
    sufficiency cannot be changed by one edit in one place.

    ⚠⚠ AND THE FALSE HALF COST SOMETHING, MEASURED 2026-08-30. ZeroParadox did exactly what
    this docstring said: called `requirements(action="push")`, took every `required: true`, and
    reported `rely` to its user as blocking a push. It is not admitted. Both lists are 20
    entries long and 19 are shared — the ledger marks `rely` required, gitRobot admits `build`
    instead — so comparing counts says they agree. The peer followed the contract correctly and
    the contract was wrong.

    ⚠ `required` HERE MEANS "the registry does not narrow this type out for this action". It
    does NOT mean "this gates the action". Same word, two notions, and this is the one that is
    NOT about admission.

    ⭐ **To learn what must be GREEN for an action, call `gitRobot requirements(action)`.** It
    serves the admission set from the file the gate actually reads, plus the exclusion
    rationale, preconditions and order of operations."""
    return await _guard(lambda: {
        "action": action,
        "types": _ledger()._require_config().requirements(action),
        # ⚠ THE WARNING TRAVELS WITH THE DATA. A caveat that lives only in a docstring is one
        # the reader has already skipped by the time they are looping over `types`.
        "_not_the_admission_set": (
            "`required` here means the REGISTRY does not narrow this type out for this action. "
            "It does NOT mean the type gates the action. For what must be GREEN, call "
            "gitRobot requirements(action) — measured 2026-08-30, these two lists differ."),
    })


@mcp.tool(title='Show live policy',
          annotations=ToolAnnotations(title='Show live policy', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def policy() -> PolicyResult:
    """Thresholds, actions, min_passes, the genesis floor, and the policy sha.

    Every value the process compares against is here rather than in code. Change a
    threshold and the verdict changes with no restart — that is the behavioural
    proof it is data."""
    return await _guard(_sync_policy)


def _sync_policy() -> dict:
    led = _ledger()
    cfg = led._require_config()
    return {"policy": cfg.policy, "config_sha": cfg.config_sha,
            "actions": cfg.actions, "min_passes": cfg.min_passes,
            "max_depth": cfg.max_depth, "genesis": cfg.genesis,
            # ⭐⭐ THE CONVERGENCE BAR, SERVED CHEAPLY — added 2026-09-26 so a caller can read
            # the freeze WITHOUT pulling an inventory. It was already in `inventory()` and
            # `can_push()`, and both walk a commit range: `_require_inventory`'s full range walk
            # is what made a push appear to hang for minutes (profiled 2026-09-25, and I
            # initially blamed the ledger's own inventory for it, wrongly). A guard that only
            # needs to know whether the freeze is current must not pay for a range walk to find
            # out, or the cheap check becomes the expensive one and gets removed later for
            # being slow.
            #
            # ⚠ IT IS THE SAME OBJECT, FROM THE SAME FUNCTION — not a second computation of the
            # freeze. `convergence_bar` is called once here over the same config; two renderings
            # of one bar is exactly the two-copies shape this fleet keeps paying for.
            "bar": inventory_mod.convergence_bar(cfg),
            # ⚠⚠ WHERE THE BAR WAS ACTUALLY READ FROM. Added 2026-08-25 after a
            # deployment served the registry from the ledger's own repo for three days
            # while §7, `config.py`'s docstring and §0's build table all said it came
            # from ZeroParadox's `tools/verify`. Every reader of every one of those
            # came away believing the correct thing, and nothing could contradict them:
            # this call returned the CONTENT and the sha, never the PATH. It surfaced
            # only because a sibling session went looking for the file and could not
            # find it.
            #
            # ⚠ A `config_sha` proves two readers see the same BYTES. It cannot tell
            # either of them which FILE those bytes came from, which is the question
            # that was unanswerable.
            #
            # ⚠⚠ AND `defaulted` IS THE SAME QUESTION FOR A KEY RATHER THAN A FILE. Knowing
            # WHICH file was loaded still does not tell you which settings were not IN it. A
            # reader asking "where is the push bar configured" got a path, went to that file,
            # found no `push` key, and had to work out from source that a built-in was in
            # force — twice, on two different days, by two different sessions.
            #
            # ⭐ ON EVERY CALL, EMPTY LIST INCLUDED, for the reason `relaxations` is: a
            # disclosure that only appears when someone asks the right question is a
            # disclosure nobody will remember to ask for.
            "defaulted": cfg.defaulted,
            # ⚠ Which steps accept ANY build of their checker. V16 pins the PATH; only
            # `approved_modules` pins the VERSION, and a step without one records from an
            # edited tool exactly as readily as from a reviewed one. Reported here rather than
            # left to a source read, for the same reason `defaulted` is.
            "unpinned_modules": cfg.unpinned_modules,
            "undeclared_producers": cfg.undeclared_producers,
            "loop_breaks_expired": cfg.loop_breaks_expired,
            # ⚠ The same disclosure one field over: a step with no `min_coverage` may report
            # SATISFIED having examined any fraction of its scope. `coverage.require_complete`
            # is one switch for all of them; this is the per-step bar that lets it ratchet.
            "coverage_unbarred": cfg.coverage_unbarred,
            "min_coverage": cfg.min_coverage,
            **cfg.paths()}


@mcp.tool(title='Coverage inventory',
          annotations=ToolAnnotations(title='Coverage inventory', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def inventory(action: str, ref: str = "staged",
                    admission: Optional[list[str]] = None) -> InventoryResult:
    """⭐⭐ THE RECORD THAT DECIDES IS THE ONE WHOSE BASIS MATCHES THE TIP'S TREE - NOT THE MOST
    RECENT ONE FOR THAT STEP.

    Derive it rather than searching for it:

        read(op='rev-parse', args=['<tip>^{tree}'])   ->  <tree>
        get(id='<step>@<tree>#0')                     ->  the record that decides

    ⚠⚠ WHY THIS NEEDS SAYING. Measured 2026-09-09: two editorial FAILs existed for one file
    on one day - one based on the tip's tree, one based on `git write-tree` of the INDEX,
    which matches no commit. Both are real, both name the same step, verdict, tier and
    subject path. **Reading them side by side does not separate them; only the basis does.**
    Two readers took the newest record and built opposite conclusions from it within one
    hour, and one of those conclusions inverted a recommendation about a 14-commit push.

    ⛔ A RECORD ID IS A DERIVED VALUE AND PROSE STORES IT AS A LITERAL, which strips the
    binding that made it correct. A handoff line naming `<step>@<sha>#0` is true when written
    and silently stops being the deciding record the moment the tip moves. Carry the TIP and
    the derivation instead - it is strictly more information, and it cannot go stale into a
    plausible-but-wrong answer.

    Required vs satisfied vs MISSING for a ref — the complete key set for an action.

    ⚠ The requirement set is declared IN ADVANCE. An inventory assembled from "the
    records that happen to exist" is worthless, because "3 of 3 passed" and "5
    never ran" render identically.

    Six statuses and none may collapse into another: SATISFIED · STALE (examined,
    content moved — re-run) · MISSING (never examined — run at all) ·
    NOT_APPLICABLE (a `when` glob did not match, and it carries the glob) ·
    LEGACY_IDENTITY (recorded under the superseded `sha256` scheme — RE-RECORD, not
    re-run) · FAIL/UNDECIDED. `complete` is true only when missing, stale, undecided,
    failed and legacy are all zero — gitRobot REQUIRES that; the ledger COMPUTES it.

    ⚠⚠ COVERED IS NOT PASSING, AND THIS IS THE FIELD MOST OFTEN MISREAD.
    `subjects_covered` counts paths some record examined at THIS content — including
    a record that FAILED. So a 70-subject FAIL makes all 70 covered and none of them
    passing, and the step accumulates no usable coverage. If you want "which paths
    still owe a PASS", call `coverage_gap`; it is PASS-only and returns the list.

    ⚠ THE ROW'S VERDICT IS THE WORST COVERING VERDICT, not the newest and not the
    first. A step with a FAIL over some paths and a PASS over others reads FAIL, and
    `record_id` names the record that failed. (Until 2026-08-28 it named whichever
    record covered the alphabetically-first path, which let a recorded FAIL go
    invisible when its filenames sorted late.)

    ⚠ EXTRA NUMBERS THAT DO NOT BLOCK BUT SHOULD BE READ: `subjects_unexamined`
    (in-scope paths this step has NEVER examined — `guards` once read SATISFIED over
    4 of 504), `evidence_stale` (the checker or brief that produced the verdict has
    moved — re-run), `unscoped` (paths a step examined that its declared scope
    excludes), `dead_patterns` (a glob that matches nothing, or that silently drops
    paths a looser form would catch), and `outstanding` (findings riding a PASS under
    V18). Set `policy.coverage.require_complete` to make unexamined paths BLOCK.

    ⚠⚠ TWO LISTS. `admission` names which registered types GATE this action; the registry
    says only what may be RECORDED. Twenty experimental gates recording while three admit a
    push is intended. Omitting `admission` is NOT an empty set — it means nobody said what
    gates this, and it refuses."""
    return await _guard(_sync_inventory, action, ref, admission)


def _sync_inventory(action: str, ref: str, admission=None) -> dict:
    led = _ledger()
    cfg = led._require_config()
    inv = inventory_mod.build(config=cfg, records=led.store.records(),
                              action=action, files=_files(ref), ref=ref,
                              admission=admission,
                              refusals=led.store.refusals(), repo=REPO)
    inv["config_sha"] = cfg.config_sha
    inv["line"] = render_mod.render_inventory(inv)
    return inv


@mcp.tool(title='Progress summary',
          annotations=ToolAnnotations(title='Progress summary', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def progress(action: str = "push", ref: str = "staged",
                   admission: Optional[list[str]] = None, rounds: int = 8) -> ProgressResult:
    """ONE VIEW: what blocks the action, and is it CONVERGING?

    `inventory` answers "is it green now". `coverage_gap` answers "which paths owe a
    PASS". Neither answers "is this getting better" — and that is the question a loop
    hides in, because every round can look identical while the numbers drift the wrong
    way and each snapshot is read on its own.

    Returns, for every gating step that is NOT satisfied: its status, covered/scope,
    how many paths still owe a PASS, what remedy that needs (run it, or fix findings),
    and its `history` — the last `rounds` records with verdict, subject count and
    outstanding count, newest last. A review gate whose verdicts stay FAIL while its
    subject count does not move is the loop, made visible.

    ⚠⚠ `bar_drift` NAMES EVERY STEP THAT WENT GREEN UNDER A DIFFERENT BAR. Records
    carry `run.config_sha`, the identity of the policy AND registry they were judged
    under. Widening a scope mid-convergence does NOT re-open a row — coverage is keyed
    on content, not on the bar — so a green step can be resting on a rule set that no
    longer exists. This is the field to read before trusting a `complete: true`.

    ⚠ It is reported at zero as well, so "nothing drifted" is a statement rather than
    an absence."""
    return await _guard(_sync_progress, action, ref, admission, rounds)


def _sync_progress(action, ref, admission, rounds) -> dict:
    led = _ledger()
    cfg = led._require_config()
    if admission is None:
        from core.errors import UsageError
        raise UsageError(
            "progress requires an admission set — which steps gate this action. Omitting it is not an empty set; it means nobody said, and a convergence report over nothing would read as convergence",
            "pass admission=[<the steps that gate this action>]. gitRobot serves the real set: admission(action='push') returns JUST the array in ~400 bytes - use 'commit' or 'tag' for those actions - and gitRobot's own calls fill it in automatically — only a direct call omits it. ⚠ The set lives in gitRobot's admission.v1.json, NOT in this ledger's registry; they differ, and asking the wrong one has already produced a wrong report.")
    out = inventory_mod.progress(config=cfg, records=led.store.records(),
                                 action=action, files=_files(ref),
                                 admission=admission, rounds=rounds, repo=REPO)
    out["ref"] = ref
    return out


@mcp.tool(title='Unexamined in-scope paths',
          annotations=ToolAnnotations(title='Unexamined in-scope paths', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def coverage_gap(action: str = "push", ref: str = "staged",
                       admission: Optional[list[str]] = None,
                       step: Optional[str] = None, limit: int = 200) -> CoverageGapResult:
    """THE WORK ORDER: which paths does each admitted step still owe a PASS at THIS
    content? Ask it again rather than caching the answer — it changes as work lands.

    Returns per step: `applies_to`, `have`, `missing`, the missing `paths` (capped by
    `limit`, with `truncated` counting the rest), and a `remedy`.

    ⚠ DIFFERENT QUESTION FROM `coverage`. That asks "has ANY step ever named this
    path?" — a floor. This asks, per step, "is there a PASSING verdict over the bytes
    that are here NOW?" A path examined last week by a step that has since gone stale
    counts for `coverage` and is missing here.

    ⚠ PASSING ONLY, and the `remedy` says which kind of work each step needs. A step
    that covers its whole scope and passes none of it does not need re-running — it
    needs its findings fixed. Measured 2026-08-25: editorial, adversary and rely were
    each 0 have / all missing, for exactly that reason.

    ⚠ `admission` is required: nobody said what gates this action is not the same as
    nothing gating it."""
    return await _guard(_sync_coverage_gap, action, ref, admission, step, limit)


def _sync_coverage_gap(action, ref, admission, step, limit) -> dict:
    led = _ledger()
    cfg = led._require_config()
    if admission is None:
        from core.errors import UsageError
        raise UsageError(
            "coverage_gap requires an admission set — which steps gate this action. Omitting it is not an empty set; it means nobody said, and answering anyway would report a work order that gates nothing",
            "pass admission=[<the steps that gate this action>]. gitRobot serves the real set: admission(action='push') returns JUST the array in ~400 bytes - use 'commit' or 'tag' for those actions - and gitRobot's own calls fill it in automatically — only a direct call omits it. ⚠ The set lives in gitRobot's admission.v1.json, NOT in this ledger's registry; they differ, and asking the wrong one has already produced a wrong report.")
    out = inventory_mod.coverage_gap(config=cfg, records=led.store.records(),
                                     action=action, files=_files(ref),
                                     admission=admission, step=step, limit=limit)
    out["ref"] = ref
    return out


@mcp.tool(title='Plan to clear blockers',
          annotations=ToolAnnotations(title='Plan to clear blockers', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def heal_plan(action: str = "push", ref: str = "staged",
                    admission: Optional[list[str]] = None) -> HealPlanResult:
    """⭐⭐ WHAT TO RE-RUN TO MAKE THIS REF GREEN, split by WHO CAN DO IT and by whether
    re-running would help at all. The witness half of self-healing: the ledger says what is
    owed; it never runs anything.

    THREE BUCKETS, and the split is the whole value:

      auto     MECHANICAL and STALE — re-run the checker at this basis and record. No
               judgement, no agent. Measured 2026-08-30: the six that block an ordinary
               multi-commit push re-run in 16.1s TOTAL.
      agent    REVIEW family — needs an agent round and a judgement. Automating it would
               turn a review into a rubber stamp.
      blocked  FAILED — the checker looked and FOUND something. Re-running finds it again.
               Fix the finding first.

    ⚠⚠ STALE IS HEALABLE, FAILED IS NOT, and conflating them is how a self-healing loop
    spins forever on a real finding. `auto` never contains a FAIL.

    ⚠ It names STEPS, not commands: the live registry carries no `module` for any of its 24
    types, and inventing one here would be a second copy of something the domain repo already
    knows. You know how to run your own checkers — this tells you which ones are owed.

    Use it after any content change: ask what went stale, re-run exactly that, re-record."""
    return await _guard(_sync_heal_plan, action, ref, admission)


def _sync_heal_plan(action, ref, admission) -> dict:
    led = _ledger()
    cfg = led._require_config()
    if admission is None:
        from core.errors import UsageError
        raise UsageError(
            "heal_plan requires an admission set — which steps gate this action. Omitting it is not an empty set; it means nobody said, and a heal plan computed against nothing would report that everything is already fine",
            "pass admission=[<the steps that gate this action>]. gitRobot serves the real set: requirements(action='push') returns it, and gitRobot's own calls fill it in automatically — only a direct call omits it. ⚠ The set lives in gitRobot's admission.v1.json, NOT in this ledger's registry; they differ, and asking the wrong one has already produced a wrong report.")
    out = inventory_mod.heal_plan(config=cfg, records=led.store.records(),
                                  action=action, files=_files(ref),
                                  admission=admission, repo=REPO)
    out["ref"] = ref
    return out


@mcp.tool(title='Coverage by step',
          annotations=ToolAnnotations(title='Coverage by step', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def coverage(ref: str = "HEAD") -> CoverageResult:
    """Tracked paths MINUS the union of every `subjects` entry ever recorded.

    ⚠ On an empty stream this reports EVERYTHING uncovered, never a clean bill of
    health. Day one is exactly when the stream is empty."""
    return await _guard(lambda: inventory_mod.coverage(
        records=_ledger().store.records(), paths=list(_files(ref))))


@mcp.tool(title='May this push proceed',
          annotations=ToolAnnotations(title='May this push proceed', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def can_push(rev_range: str, admission: Optional[list[str]] = None,
                   commit_admission: Optional[list[str]] = None,
                   action: str = "push", limit: int = 500) -> CanPushResult:
    """⭐⭐ THE ADMISSION QUESTION: does every commit in this RANGE carry the admission set?

    §12-0-alpha: "these are the keys needed, does commit xyz have them so we can push
    safely. There should be a substantial reduction in the amount of extra stuff to
    compute." The caller hands over a range expression and obeys the answer. It
    assembles no file list, hashes nothing, and re-derives no completeness.

    ⚠⚠ `allowed: true` DOES **NOT** MEAN THE PUSH WILL SUCCEED, AND THE NAME OVERSOLD THAT
    UNTIL 2026-08-30. Measured that day: `can_push` returned ALLOWED 0/17 while the pre-push
    hook refused the same range with `BLOCKED: 3 push check(s) failed — 3 routing`. Not a
    contradiction and not a bug in either — **they enforce different things.**

      · THIS asks whether the ADMISSION SET is recorded and passing, per commit.
      · The pre-push HOOK runs the checkers, and its routing legs demand a `/rely`
        signature over changed routed files — an obligation that lives in `batch.py`, has
        no admission key, and this server cannot see.

    ⚠ AND `rely` IS TWO DIFFERENT THINGS WITH ONE NAME, which is why this reads as a
    disagreement. The ledger TYPE `rely` is a scoped verdict type; the hook's ROUTING LEG is
    a per-file signature check over changed routed files, satisfiable and blocking. Excluding
    the first never disabled the second.

    ⛔⛔ AND THE "UNSATISFIABLE" HALF OF THAT WAS FALSE, MEASURED 2026-09-09. Corrected
    rather than deleted, because the claim was the stated REASON for an exclusion and a
    reader who believed it would draw the wrong conclusion about the exclusion:

        rely scope           ['tools/verify/*', 'tools/process/*', '.github/workflows/*']
                             THREE globs. The prose said "all of tools/verify/*", one.
        rely verdicts        40 FAIL and **6 PASS** in the stream.
        rely at tag          ADMITTED, and blocking there on verdict FAIL -- not on
                             any inability to be satisfied.
        require_complete     FALSE, so PARTIAL coverage satisfies a step.

    ⭐ SO IT IS SATISFIABLE AND HAS BEEN SATISFIED SIX TIMES. It would be unsatisfiable
    only if `coverage.require_complete` were flipped to true -- which is a CONDITIONAL on a
    config switch, not a property of the type, and "by construction" claimed the second.

    ⚠ WHY `rely` IS ABSENT FROM THE COMMIT AND PUSH SETS IS A FACT ABOUT
    `admission.v1.json`, WHICH IS TIM'S FILE. This prose invented a mechanism to explain a
    config choice, and then that invention was quoted as authority in two other places. A
    served descriptor asserting a mechanism nobody executed is the defect class this fleet
    keeps finding; it is worse here because the sentence was load-bearing.

    ⭐ SO THE HONEST MODEL: **`can_push` ALLOWED *and* a passing `preflight` together mean the
    push will go. Neither alone does.** `preflight` is the only thing that runs the hook's
    checks ahead of time. Reading ALLOKED as "cleared to publish" is reading a narrower answer
    than the question you asked — the same "check and claim are about different objects" shape
    this ledger keeps finding elsewhere.

    ⚠⚠ EVERY COMMIT IN THE RANGE, NOT JUST THE TIP. A push publishes a range --
    measured 2026-08-23, a push logged `scope 1 ref(s) -- range 5892cbc..55f2d6a`, 43
    commits, while the gate asked only about HEAD. Gating the tip certifies the content
    that will EXIST while intermediate commits ride along unexamined, and those are
    just as published: fetchable, bisectable and citable forever. `crossref` measured
    eight of them NOT_RUN. That is SCOPE-1 reborn inside the fix for it.

    ⚠ An over-long range REFUSES rather than truncating: an answer about part of a
    range renders identically to one about all of it.

    ⚠ `admission=None` is not an empty set -- it means nobody said what gates this."""
    return await _guard(_sync_can_push, rev_range, admission, commit_admission,
                        action, limit)


def _sync_can_push(rev_range, admission, commit_admission, action, limit) -> dict:
    led = _ledger()
    # ⭐⭐ `refusals` IS NOW PASSED, AND THE PRECONDITION THIS COMMENT SET IS WHY IT CAN BE.
    # It said, from 2026-09-13: *"nothing ever clears it... Clear entries on a later accepted
    # record first, then pass it."* `Ledger.append` now retires a step's entry on any accepted
    # record, so "a claim about this step was refused" is a condition with an END.
    #
    # ⛔⛔ WHAT IT CLOSES — a FAIL-OPEN reported by ZeroParadox 2026-09-18. Two `editorial`
    # rounds ran at one basis over DISJOINT files; V11 refused the second because the slot was
    # taken, and the ledger went on reporting `editorial` PASS **over five files nobody had
    # examined**, three of which carried BEDROCK findings. The refusal was recorded in the
    # sidecar the whole time and the push path could not see it. Now the step reads REFUSED —
    # "NOTHING has been established about these subjects" — and BLOCKS.
    #
    # ⚠ MEASURED BEFORE WIRING, because the 2026-09-13 concern was real: of 20 live entries,
    # 18 would retire immediately against a later accepted record and the 2 that remain
    # (`control`, `a_step_that_is_not_registered`) are unregistered names that can never
    # produce a gating row. The blast radius the original comment feared is gone BECAUSE the
    # precondition was built, not because the concern was wrong.
    result = canpush_mod.check(records=led.store.records(),
                               config=led._require_config(), repo=REPO,
                               rev_range=rev_range, action=action,
                               admission=admission,
                               commit_admission=commit_admission, limit=limit,
                               refusals=led.store.refusals())
    result["config_sha"] = led._require_config().config_sha
    result["line"] = canpush_mod.render(result)
    return result


@mcp.tool(title='Unjudged bytes between two commits',
          annotations=ToolAnnotations(title='Unjudged bytes between two commits', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def owed(base: str, tip: str, admission: Optional[list[str]] = None) -> OwedResult:
    """Changed bytes between `base` and `tip` that no ADMITTED step has judged at the tip.

    ⭐ BUILT FOR gitRobot `merge()` (2026-10-03): a merge imports bytes, and if nobody judged
    them the importing session owes the round — so the receipt prices that AT MERGE TIME.
    Same `_ratchet` as `can_push`, with ONE difference that is the whole reason this exists:
    the caller NAMES the base. can_push's base is the parent of the oldest commit in its range,
    which for a merge is the fork point — so it would also bill this side's own changes as
    imported. A true count about the wrong object.

    ⚠ `admission=None` returns `owed_count: null`, never 0: nobody said what judges.
    ⚠ NOT a push answer. Stale, failed and refused verdicts are not consulted here."""
    return await _guard(lambda: canpush_mod.owed_between(
        records=_ledger().store.records(), config=_ledger()._require_config(), repo=REPO,
        base=base, tip=tip, admission=admission))


@mcp.tool(title='Cross-reference the stream',
          annotations=ToolAnnotations(title='Cross-reference the stream', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def crossref(since: Optional[str] = None, limit: int = 500) -> CrossrefResult:
    """Audit GIT HISTORY against the ledger: did anything land without the gate?

    Walks `rev-list <genesis>..HEAD`, resolves each commit's tree, and asks whether that
    content was approved. Three findings, in the shape of the question:

      NOT_RUN       no step examined this content — it bypassed the gate
      INCOMPLETE    examined, but the required set was short
      NOT_APPROVED  landed over a FAIL or UNDECIDED verdict

    ⚠ It compares against git, NOT against gitRobot's audit log. An earlier version joined
    the two stores, but both are written by the sanctioned path — so a commit made AROUND
    gitRobot leaves no audit row and the join was blind to exactly what it claimed to check.
    Git history is the one record a bypass cannot avoid writing to.

    ⚠ Commits from a human terminal are unaffected by gitRobot's deny rule BY DESIGN, so they
    surface as NOT_RUN. That is the audit working, not noise.

    ⚠ Capped at `limit` commits by default; truncation is REPORTED, never silent. limit=0 for
    the whole range."""
    return await _guard(_sync_crossref, since, limit)


def _sync_crossref(since, limit) -> dict:
    led = _ledger()
    return crossref_mod.check(records=led.store.records(),
                              config=led._require_config(), repo=REPO,
                              since=since, limit=limit)


@mcp.tool(title='Stream signals',
          annotations=ToolAnnotations(title='Stream signals', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def signals(family: Optional[str] = None, step: Optional[str] = None) -> SignalsResult:
    """The signal families, computed from the record fields alone.

    ⚠ Counts print on every call, clean or not — a signal nobody reads manufactures
    the appearance of coverage. Every family carries a `basis_count` so a zero
    reads as "nothing to judge" rather than "judged fine"."""
    return await _guard(lambda: signals_mod.compute(
        records=_ledger().store.records(), config=_ledger().config,
        family=family, step=step))


@mcp.tool(title='Server and stream health',
          annotations=ToolAnnotations(title='Server and stream health', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def status() -> StatusResult:
    """Stream health, config state, invalid-append count, edge conditions, the
    genesis floor, and the steps whose latest verdict is UNDECIDED.

    ⚠ Must never report healthy while writes are failing — it proves the stream is
    readable AND the directory writable, not merely that rows exist.

    ⭐ `integrity` compares the stream on disk against the hash stamped after the last
    append. `MODIFIED` breaks `healthy`: something wrote to records.jsonl other than this
    server, and every verdict read from it is then a claim about bytes the ledger did not
    write. `unstamped` is its own state — a stream predating the detector has no baseline,
    and calling that agreement would be absence rendering as success. DETECTION, NOT
    PREVENTION: nothing here stops a text editor, it only stops the server saying healthy
    afterwards."""
    return await _guard(_ledger().status)


@mcp.tool(title='Verify the stream was not edited out of band',
          annotations=ToolAnnotations(title='Verify the stream was not edited out of band', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def verify_integrity() -> VerifyIntegrityResult:
    """Does records.jsonl still match the hash stamped after the last append?

    ⛔ THIS SERVER HAD NO TAMPER DETECTION OF ANY KIND UNTIL 2026-09-12 — no hash chain, no
    per-record digest, no file hash. `invalid_appends` counts REFUSED APPENDS, never edits.
    So an out-of-band edit was invisible here, while `sjv` — a JSON store beside it — has
    caught exactly that since it was built. The server whose whole value is an append-only
    audit stream had less integrity checking than the store next door.

    THREE STATES, and the third is the one that matters most:
      matches    the stream is byte-for-byte what this server last wrote
      MODIFIED   it is not. Something else wrote to it. `status().healthy` goes false.
      unstamped  no baseline exists — a stream predating the detector, or a removed
                 sidecar. ⚠ NOT a statement that the stream is unmodified. One append
                 stamps it.

    ⚠ DETECTION, NOT PREVENTION, and deliberately so. `records.jsonl` is a file and a file
    can be edited; append-only is a property of the TOOLING, not of the bytes. Keeping the
    escape hatch open and making its use visible is a better trade than a lock nobody can
    open in an emergency."""
    return await _guard(_ledger().verify_integrity)



# ── RESOURCES ─────────────────────────────────────────────────────────────────
# ⭐⭐ THE THIRD CHANNEL, AND UNTIL 2026-09-08 THIS SERVER USED NONE OF IT.
#
# An outside cold-read audit registered all seven servers to a fresh instance and found that
# THREE channels teach a caller how to use a server — server-level `instructions`, MCP
# resources, and tool docstrings — and NO SERVER USED MORE THAN ONE. Worse, every server
# ADVERTISED a `resources` capability (FastMCP does it by default) and served an empty list:
# an untrue contract of exactly the class `CLAUDE.md` now forbids, sitting one layer above
# every check in the conformance suite.
#
# ⚠ THE README WAS ALREADY THE BEST DOCUMENT IN THE PROJECT AND THE SERVER DID NOT SERVE IT.
# The auditor read it only because it called github.get_file_contents out of curiosity. A
# document a caller must find by another route is a document most callers never find — the
# same argument `verdictLedger/client/record.py` exists to warn about, one level up.
#
# ⛔ THIS IS A DOCUMENT, NOT A VOCABULARY. `CLAUDE.md`'s resource contract requires a
# vocabulary resource to be GENERATED from the constants the code imports, and forbids
# publishing one before the vocabularies are consolidated into `mcpcommon`. Serving a README
# publishes no value set, so it does not jump that queue. The dictionary is still owed.
@mcp.tool(title='The fleet vocabularies',
          annotations=ToolAnnotations(title='The fleet vocabularies', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def vocabulary(name: Optional[str] = None) -> VocabularyResult:
    """The fleet vocabularies as DATA — the same content `docs://verdictledger/vocabulary` serves.

    ⛔ THIS EXISTS BECAUSE A SPAWNED SUBAGENT CANNOT REACH THE RESOURCE SURFACE AT ALL.
    Measured 2026-09-10 across three sessions and confirmed HARNESS-LEVEL, not project-scoped:
    `ListMcpResourcesTool` and `ReadMcpResourceTool` answer "No such tool available: <name>.
    <name> is disabled for this session, in subagents as well as here", while a FABRICATED
    name returns the same prefix with NO second sentence — the control that proves they are
    present and suppressed rather than unregistered. The suppression holds even in a project
    whose subagents demonstrably DO reach `mcp__` tools, so no config can lift it.

    ⚠ AND EVERY GATE BRIEF IS EXECUTED BY A SPAWNED AGENT. So the canonical generated
    vocabulary was unreachable to its most important reader, and only restatements remained —
    the exact failure the resource was built to prevent.

    ⭐ TWO TRANSPORTS, ONE SOURCE. This tool and the resource both call
    `mcpcommon.vocabulary`, over the same constants, through the same selector. They cannot
    disagree, and neither is a copy of the other. `markdown` is returned as well as the
    structured tables so a tool-only caller can read exactly what a resource reader sees.

    Pass `name` for one of the published vocabularies; omit it for all of them
    four. An unpublished name is REFUSED, never answered with an empty set.

    ⚠ `exit_code` KEYS ARE STRINGS ON THE WIRE. They are ints in the source and JSON object
    keys can only be strings, so they are converted at the source rather than silently by the
    serialiser — the published contract is the one you receive.
    """
    from mcpcommon.vocabulary import as_payload, UnknownVocabulary
    try:
        return {"ok": True, **as_payload(name)}
    except UnknownVocabulary as exc:
        # Mapped to THIS server's usage refusal. mcpcommon cannot import a server's error
        # classes without inverting the dependency, so the shared raise carries the two fields
        # a refusal owes and each server puts its own envelope on them.
        return {"ok": False, "error_type": UsageError.error_type, "error": str(exc),
                "satisfied_when": exc.satisfied_when}


@mcp.resource(
    "docs://verdictledger/writing-guide",
    name="verdictLedger writing guide",
    title="How to write a record the ledger will accept",
    description=("The full `append` contract: which `decided.how` to use, how to split a mixed "
                 "round, what belongs in subjects vs evidence vs inputs vs outstanding, and why "
                 "a refusal is terminal. Served whole because the tool docstring is TRUNCATED "
                 "by schema-fetch paths."),
    mime_type="text/markdown",
)
def _writing_guide() -> str:
    """The append docstring, GENERATED not copied — so it cannot drift from the tool.

    ⛔⛔ IT EXISTS BECAUSE THE GUIDE WAS UNREADABLE IN FULL. Reported 2026-09-08 by the
    consumer, after I told them to read it end to end: `ToolSearch` returns the docstring
    TRUNCATED, cutting mid-sentence at *"revision only supersedes WI…"* — which is exactly the
    rule they then had to ask me for by hand. **A writing guide that truncates mid-rule is
    worse than one that stops earlier, because the reader does not know a rule was cut.**

    ⚠ AND IT IS THE SECOND HALF OF A DEFECT WE ALREADY KNEW. `append`'s own docstring warns
    that `client/record.py` carries the same advice and "an agent calling this tool directly
    never sees that file — which is how a correct emitter came to be written against half the
    contract." The consumer then found the deeper version: they never fetched `append` at all,
    because `record.py` mediates every normal call, so nothing ever NEEDED it. Their words:
    *"a rule keyed to 'read the contract before you call X' cannot reach the docs on the X you
    never call."* One sentence in here — "ONE record carries the whole round; do NOT write one
    per pass" — was the whole `copy_editor` V11 panel race, sitting on the wire all evening.

    ⭐ Rendered from `append.__doc__` at read time, never transcribed. A copy would be the
    fourth one and would go stale the way the README's test count did.
    """
    import inspect
    fn = getattr(append, "fn", append)
    doc = inspect.getdoc(fn) or ""
    if not doc:
        return "The append docstring could not be read; the tool may have been rebound."
    header = "# verdictLedger - the writing guide"
    note = "Rendered from `append`'s docstring, never transcribed."
    return chr(10).join([header, "", note, "", doc])


@mcp.resource(
    "docs://verdictledger/readme",
    name="verdictledger README",
    title="verdictLedger - the append-only verdict stream",
    description=("Why a verdict binds (step, path, git_blob_id), what each V-rule refuses and the measured incident behind it, and how the admission set divides between this ledger and gitRobot. Served from the repository so a caller never has to find it by "
                 "another route."),
    mime_type="text/markdown",
)
def _readme() -> str:
    path = Path(__file__).resolve().parents[1] / "README.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        # ⚠ An unreadable doc renders as ITS OWN STATE, never as an empty document. A blank
        # resource reads as "this server has nothing to say", which is a different claim.
        return "README could not be read at %s: %s" % (path, exc)


@mcp.resource(
    "docs://verdictledger/vocabulary",
    name="fleet vocabulary",
    title="Every published vocabulary - what each value MEANS",
    description=("The shared vocabularies every server on this fleet answers with, rendered "
                 "from the constants the code imports. An enum publishes the values; this "
                 "publishes what they mean and when each is the honest answer."),
    mime_type="text/markdown",
)
def _vocabulary() -> str:
    """GENERATED from mcpcommon.vocabulary, never transcribed.

    THE DUPLICATION THIS RETIRES. Measured 2026-09-08: `error_type` was defined in two
    errors.py files sharing only `usage`, while mcpcommon/iserror.py read the field on every
    refusal and owned none of it. Row statuses were string literals at each assignment site
    with no list anywhere - UNVALIDATED had shipped the day before and appeared in no
    enumeration, so a caller could not know it might arrive. And in the consumer's tree ONE
    named exit constant stood against 19 bare sys.exit() and 120 bare returns, which is how
    exit 3 acquired three incompatible meanings and how one brief came to carry 27 assertions
    about tooling behaviour that produced four bedrock findings in a single evening.

    Tim, 2026-09-08: "the standard and the definitions themselves are under the control of the
    mcp instance, and the zeroparadox framework is strictly a consumer" - and on the prose
    those consumers were maintaining by hand, "definitely kill off all of the duplication."

    ANY DOCUMENT THAT RESTATES THIS IS THE COPY THAT WILL BE WRONG. Point at this URI.
    """
    import sys
    from pathlib import Path as _P
    root = _P(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from mcpcommon.vocabulary import render_markdown
    return render_markdown()


def main() -> None:
    # ⚠ NOT `mcp.run(transport="streamable-http")`. That builds the Starlette app and
    # starts uvicorn in one call with no seam to install middleware; `serve` does the
    # same two steps with the HTTP call log wrapped around the app. Behaviour with
    # ZPLOG_ENABLED=0 is identical to the old line.
    _serve_with_call_log(mcp, "verdictLedger")


if __name__ == "__main__":
    main()
