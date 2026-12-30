"""The mediated git operations. This module owns the policy; the MCP server is transport.

Everything enforceable lives here, so ``core`` is a working library and CLI with
no MCP installed — same separation as the sibling registry, and for the same
reason: if the server is down, the rules still exist and can still be run.

What gitRobot actually buys, stated plainly so nobody over-reads it:

  * Tier 1 operations become unreachable rather than merely discouraged.
  * Tier 2 operations cannot be run with the flags that disable their gates,
    because no parameter reaches those flags.
  * Every mutating call leaves a record, INCLUDING the refused and the clean
    ones.

It does not bind an actor who controls the machine, and must not claim to. The
only sound layer is remote — branch protection plus required status checks. This
is defence in depth.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from fnmatch import fnmatch
import os
import shutil
import tempfile
import stat as _stat
# ⚠ THE ONLY DIRECT subprocess USE IN THIS MODULE, AND IT IS NOT GIT. Every git call goes through
# `gitio.run`, which is where the option guards and the audit live — nothing here may bypass it.
# This is for `mklink /J`, which has no Python equivalent that works without elevation:
# `os.symlink` on a directory needs admin or developer mode, and a tool that only works for an
# administrator is one people work around.
import subprocess
import threading
# ⚠ UTC WITH AN EXPLICIT OFFSET, BOTH SIDES OF EVERY COMPARISON — see `_elapsed_seconds`.
# `date.today()` and a naive `datetime.now()` resolve LOCALLY and have already produced a
# wrong answer in this fleet for five to six hours of every day.
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Sequence

from core import ledger as ledger_client
from core import tiers
from core import callctx
from core.audit import AuditLog, _now_iso
from core.errors import ConfigError, GitRobotError, RefusalError, RepoError, UsageError
from core import gates as gates_mod
from core.gates import Gates, _clip as _clip_output
from core.gitio import Git

# Where `worktree(action='add')` puts throwaway checkouts. Deliberately OUTSIDE
# the repository: a worktree inside the tree shows up as untracked content and
# invites exactly the `clean`/`reset` reflex Tier 1 refuses.
DEFAULT_SCRATCH = Path(os.environ.get("TEMP", "/tmp")) / "gitrobot-worktrees"

# `add -A` stages whatever is in the tree, including files this session never
# touched — and background agents write to the shared checkout concurrently.
# One scratch probe reached permanent history that way. Named paths only, with
# ONE named exception whose documented flow is add -A.
BULK_ADD_TOKENS = ("-A", "--all", ".", "-u", "--update", ":/", "*")
BULK_ADD_EXEMPT_REPO = ".claude-local"

# ⭐⭐ THE CEILING ON A RUNNING `git push`, LIFTED OUT OF `_do_push` 2026-09-21 SO A READER CAN
# BE TOLD IT. `status.in_flight` computes `stuck` by comparing elapsed time against the cap that
# actually bounds the run — and a cap it copied would be the second copy of the number, free to
# drift from the one `subprocess` is holding. Lifted rather than duplicated: `_do_push` passes
# THIS constant, so the value a caller is quoted and the value that kills the run are one object.
#
# ⛔⛔ AND IT IS **NOT** `gates.PHASE_TIMEOUT['pre-push']` (1800), WHICH IS THE OBVIOUS GUESS AND
# IS WRONG BY A FACTOR OF TWO. That 1800 bounds ONE PHASE of the hook running INSIDE this
# subprocess; this bounds the whole `git push`, hook and network together. A `stuck` computed
# against 1800 would call a legitimately-running push wedged at the 31-minute mark — a true
# elapsed time read against the wrong ceiling, which is the defect class this repo exists to
# remove, and it would fire in the one state where a caller is already anxious.
PUSH_TIMEOUT = 3600

# ⭐ WHAT merge()'s `imports_unjudged` PRICES, quoted beside the number every time (2026-10-03).
IMPORTS_UNJUDGED_SCOPE = (
    "(admitted push step, path) pairs whose bytes this merge CHANGED relative to the pre-merge "
    "HEAD and which carry NO verdict at the merged blob — the review rounds this merge imports. "
    "Base is the PRE-MERGE HEAD, not the fork point, so this side's own earlier changes are not "
    "billed here. DISCLOSURE ONLY: the merge has already happened. NOT a push answer — stale, "
    "failed and refused verdicts are can_push's business. owed_count is None when it could not "
    "be priced, never 0.")

# ⛔⛔ WHAT A PREFLIGHT PRICES, AND — THE PART THAT KEEPS BITING — WHAT IT DOES NOT.
#
# ⚠⚠ MEASURED 2026-09-26, AND IT IS THE THIRD FALSE GREEN FROM THIS ONE FUNCTION. The consumer
# ran `preflight()` against a range, got **PASSED 21/21 exit 0**, and `can_push()` REFUSED the
# same range on `copy_editor` (tip required 21, satisfied 20, stale 1). Both answers were
# correct. `preflight` runs the GATE PIPELINE; it has never consulted the admission set at all —
# zero references to `ledger_client`, `inventory` or `admission` in its 104 lines. The `21/21` is
# GATES, not admission keys, and the two numbers looking alike is coincidence.
#
# ⭐ SO IT IS NOT A COMPUTATION DEFECT, IT IS AN ABSENT CHECK, and the completeness computation
# it was suspected of was verified correct in the same measurement (`complete: false`). "Absence
# is never success" is the rule this breaks, and the absence here is a whole question.
#
# ⚠ THE PRIOR TWO INSTANCES ARE ALREADY RECORDED AT THIS FUNCTION, WHICH IS THE ARGUMENT FOR A
# FIELD RATHER THAN ANOTHER COMMENT: 2026-09-05, `would_block_push` read as the list of what
# blocks a push -> a 27-minute preflight, green, then refused on eleven intermediate commits;
# 2026-09-15, `passed` at a HEAD whose push failed on 76 files eighteen minutes later, from
# missing refs computing an empty scope. Three misreadings, three causes, one shape.
#
# ⛔ `status.would_block_push` GOT `would_block_push_scope` AND `range_question` FOR EXACTLY THIS
# AND `preflight` GOT NOTHING. The pattern already exists twice in this codebase (`cap_prices` on
# `FlightRow` is the third). This is that field, and it is ONE CONSTANT so the two surfaces that
# report a preflight cannot drift apart — a scope warning on one path and silence on the other is
# how the 2026-09-22 freeze caveat shipped half-applied.
PREFLIGHT_SCOPE = (
    "`passed` PRICES THE GATE PIPELINE ONLY, AT THIS HEAD — not the verdictLedger admission "
    "set, so `passed: true` is NOT a prediction that the push will be allowed. Measured "
    "2026-09-26: PASSED 21/21 while can_push REFUSED the same range on a stale admitted step. "
    "THE ADMISSION ANSWER IS NOW A SEPARATE FIELD: `admission_at_tip`, added the same day on "
    "Tim's ruling — read that, not `passed`, for what the ledger says. ⚠ IT IS STILL TIP-SCOPED: "
    "a push publishes a RANGE and an intermediate commit can block one both fields call clear "
    "(measured 2026-09-05, eleven of them after a green preflight). THE PUSH ANSWER IS "
    "can_push(rev_range='origin/<branch>..<branch>'), which walks every commit.")


# How long the MCP `commit` waits before handing back a run_id instead of a receipt. Under the
# client's 300 s limit: measured 2026-12-23, three commits outlived it on a busy disk, the caller
# got a bare timeout, and the commits ran on with no way to ask after them.
COMMIT_WAIT_SECONDS = 240

_SHARED_STATES: dict = {}
_SHARED_STATES_LOCK = threading.Lock()


def _shared_state(repo) -> dict:
    """Per-REPOSITORY, process-wide state every GitRobot instance must share. See __init__ for
    the 2026-10-04 measurement that made this necessary. Keyed by the resolved repo path, so two
    instances on one repo (the live server's per-call instances) share it and two different
    repos (separate test fixtures) do not."""
    key = str(Path(repo).resolve())
    with _SHARED_STATES_LOCK:
        return _SHARED_STATES.setdefault(key, {
            "merge_lock": threading.Lock(), "merge_running": [None],
            "commits_lock": threading.Lock(), "commits_running": {}, "commit_errors": {},
            "attest_lock": threading.Lock(), "attestations": {},
        })


def _refusal_id(op: str, detail: str) -> str:
    return hashlib.sha256(f"{op}|{detail}".encode("utf-8")).hexdigest()[:12]


def _first_segment(path: str) -> str:
    """The first path component, separator- and ``./``-normalised.

    Compared against a directory NAME, so it must be a segment match, not a prefix
    match. ``str.strip('./')`` looks right and is not: it strips a character SET,
    so it eats the leading dot of ``.claude-local`` and the comparison silently
    stops matching — which is exactly how the guard failed the first time.
    """
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.split("/", 1)[0]


# On a run we can SEE succeeded, the transcript answers a question nobody asked: the
# receipt already carries `decision`, `head`, `branch`, `tree` and `ok`. Keep only enough
# tail for git's own summary lines -- `[branch sha] subject` and `N files changed` --
# which is what a caller actually reads back after a commit.
_OK_TAIL_KEEP = 800


def _bound_receipt_output(out: dict) -> dict:
    """Bound the free-text fields a receipt hands back, and SAY what was dropped.

    THE DEFECT THIS REMOVES. `_receipt` clips `detail` -- but `detail` goes to
    `self.audit.append` and NEVER APPEARS IN THE RETURNED DICT. What the consumer
    receives is `extra`, which FOURTEEN call sites fill with a raw subprocess stdout and
    which `_receipt` passed through untouched. The clip protected the audit log on disk
    and not the caller, and that was invisible for five days.

    AND THE 2026-09-04 COMMENT ON THAT CLIP SAYS, IN ITS OWN WORDS, "SO THE CLIP I ADDED
    EARLIER COVERED ONE COPY AND MISSED THE OTHER" -- then the fix it introduced did the
    same thing one layer along. Bounding centrally was the right instinct aimed at the
    wrong copy: the argument for doing it in `_receipt` rather than per call site is
    exactly why it must also cover `extra`, or the fourteen sites get found one incident
    at a time, which is the outcome that comment was written to prevent.

    MEASURED 2026-09-09 OFF THE CALL LOG, WHICH PRICES THE WIRE:

        merge     2 calls   max 147,922 bytes   median 147,922
        commit    5 calls   max 147,812 bytes   median   1,011
        progress  3 calls   max  11,342 bytes   median   7,340

    That 147,922-byte payload reduced, in the consumer's words, to "manifest
    reconciliation: 11 of 11 launched; 0 bad exit(s)". All four of their last
    merge/commit calls overflowed their context outright, and an MCP response has no
    defence on the receiving end: unlike a shell command it cannot be redirected to a
    file and read selectively, so the payload is in the caller's context the instant the
    call returns. The choice is made entirely here.

    AND THE ASYMMETRY WAS BACKWARDS, WHICH IS THE PART TO REMEMBER. The two FAILURE paths
    in `merge` already truncate -- `merged.output[-2000:]` on a conflict,
    `gate.output[-4000:]` on a gate failure -- while the SUCCESS path at the end of the
    same method relays `merged.output + result.output` whole. The receipt was careful with
    the caller's context exactly where detail is wanted, and profligate exactly where
    `0 bad exit(s)` would have done.

    THE DISCLOSURE IS NOT DECORATION. `calllog.py` already holds the rule this follows:
    `req_bytes`/`resp_bytes` price the WIRE, never the stored excerpt. A clipped output
    that renders like a complete one is this project's recurring defect, and it would be
    worst here, in the record of what an operation did. So `output_bytes` is always the
    FULL length and `output_truncated` says plainly whether anything was cut.

    NARROW ONLY WHERE SUCCESS IS AFFIRMATIVELY VISIBLE -- `decision == "allowed"` and `ok`
    not False. An unknown state takes the GENEROUS branch, because "absence is never
    success" cuts this way round: a caller given too much output is inconvenienced, and a
    caller given too little cannot see why something failed. The safe direction is more.
    """
    succeeded = out.get("decision") == "allowed" and out.get("ok") is not False
    for field in ("output", "error"):
        text = out.get(field)
        if not isinstance(text, str):
            continue
        full = len(text)
        kept = _narrow_passing_output(text) if succeeded else _clip_output(text)
        out[field] = kept
        out[field + "_bytes"] = full
        out[field + "_truncated"] = len(kept) != full
    return out


def _narrow_passing_output(text: str) -> str:
    """Keep the TAIL of a transcript whose run SUCCEEDED, and say what was dropped.

    Tail, not head: git prints its own result lines -- `[branch sha] subject`,
    `N files changed` -- AFTER the hook's transcript, and those are what a caller reads
    back. `_clip_output` keeps head AND tail because a FAILING gate states its reason at
    the end and the plan at the start; on a pass, neither end is interesting except the
    last few lines.

    SHARED BY TWO CALL SITES ON PURPOSE. `_bound_receipt_output` covers everything that
    goes through `_receipt`; `preflight_status` does NOT go through `_receipt` and needs
    the identical rule. Two copies of a narrowing policy is how the receipt clip came to
    guard the audit log and not the wire in the first place.
    """
    if len(text) <= _OK_TAIL_KEEP:
        return text
    marker = (
        "... [" + str(len(text) - _OK_TAIL_KEEP) + " characters elided by gitRobot -- "
        "this run PASSED, so the passing transcript is dropped and the tail kept. "
        "The `_bytes` field beside this prices the whole of it.] ...\n\n"
    )
    return marker + text[-_OK_TAIL_KEEP:]


class GitRobot:
    def __init__(self, repo: str | os.PathLike, *, data_path: str | os.PathLike,
                 actor: str = "cli", scratch: Optional[Path] = None):
        self.git = Git(repo)
        self.repo = self.git.repo
        self.audit = AuditLog(data_path)
        self.gates = Gates(self.repo)
        self.actor = actor
        self.scratch = Path(scratch) if scratch else DEFAULT_SCRATCH
        # ⛔⛔ PROCESS-WIDE, NOT PER-INSTANCE. The server builds a FRESH GitRobot for EVERY MCP
        # call (`gitrobot_server.server._robot`), so state held on `self` is invisible to every
        # other call. Measured 2026-10-04 by ZeroParadox: both first live attest() calls answered
        # "no armed attestation" while the commit that armed it was still in flight — armed on
        # one instance, looked up on another. The SAME defect silently disabled the merge lock
        # across calls and made a running merge/commit read `died` in status(). Every test
        # passed because each drove ONE instance: a control testing a proxy for the property.
        shared = _shared_state(self.repo)
        self._shared = shared
        self._merge_lock = shared["merge_lock"]          # one merge at a time — see merge()
        self._commits_lock = shared["commits_lock"]      # guards the dict; commits stay concurrent
        self._commits_running = shared["commits_running"]
        # in-memory pass attestations, armed after a gate passes and disarmed when the git
        # commit that follows returns — see attest(). NEVER persisted: no file to forge.
        self._attest_lock = shared["attest_lock"]
        self._attestations = shared["attestations"]
        # Long-form refusals, keyed by id, for `explain`. In-process only: the
        # durable copy is the audit record, which `explain` falls back to.
        self._refusals: dict[str, dict] = {}

    # -- helpers ---------------------------------------------------------------

    def _target(self, repo_mode: str, worktree: Optional[str] = None) -> Git:
        """The main tree, the ONE named nested repository, or a worktree GIT VOUCHES FOR.

        ⚠⚠ `worktree` IS NOT A FREE PATH, AND THE DISTINCTION IS THE WHOLE SAFETY ARGUMENT.
        `sub_repo`'s docstring says taking a path argument "would reopen the general-proxy hole
        this class exists to close" — correct, and the objection is to paths the CALLER INVENTS,
        not to paths as such. This one is validated against `git worktree list`: the caller can
        name only something git already reports as a worktree of THIS repo, and the only way
        into that set is `worktree(action='add')`, which gitRobot owns. A path outside the repo,
        a different repository, a removed worktree, or a made-up string is simply not in the
        list and is refused.

        ⭐ THAT IS A STRONGER CHECK THAN `sub_repo`'s, which validates with two hand-written
        tests (`parents` contains the repo, `.git` exists). This one asks git.

        ⚠ WHY IT EXISTS: concurrent edits. A worktree has its own HEAD, index and working tree,
        so two sessions can author in two worktrees without contending for the state they would
        otherwise share. Until now the mediated path could not reach a worktree at all — you
        could read and run checkers in one, but not commit from it — which is why the intended
        worktree-per-change flow lapsed into serial commits on one branch.
        """
        if worktree:
            if repo_mode not in ("", "main", None):
                raise UsageError(
                    f"worktree and repo_mode={repo_mode!r} are mutually exclusive; a nested "
                    f"repository has no worktrees of its own")
            resolved = Path(worktree).resolve()
            known = self._worktree_paths()
            if resolved == self.repo:
                raise UsageError(
                    "that is the main checkout, not a worktree; omit `worktree` to target it")
            if resolved not in known:
                raise self._refuse(
                    "worktree.target", {"worktree": str(worktree)},
                    f"git does not list {resolved} as a worktree of this repository.",
                    "worktree(action='list') shows what is targetable. Create one with "
                    "worktree(action='add') — gitRobot will not accept a path git has not "
                    "vouched for, because that is the general-proxy hole the repo modes exist "
                    "to close.",
                    # a foreign path that exists is the general-proxy case; one that is gone
                    # is usually a reaped worktree or a typo
                    refusal_class="policy" if resolved.exists() else "operational"
                )
            return Git(resolved, timeout=self.git.timeout)
        if repo_mode in ("", "main", None):
            return self.git
        if repo_mode == BULK_ADD_EXEMPT_REPO:
            return self.git.sub_repo(BULK_ADD_EXEMPT_REPO)
        raise UsageError(
            f"unknown repo mode {repo_mode!r}; expected 'main' or "
            f"{BULK_ADD_EXEMPT_REPO!r}. gitRobot does not accept repository paths."
        )

    def _refuse(self, op: str, args: Any, what: str, alternative: str, *,
                reason: Optional[str] = None, target: Optional[Git] = None,
                own_run: bool = True, refusal_class: str) -> RefusalError:
        """Record the refusal, then return the error for the caller to raise.

        Refusals are audited exactly like allowed operations. A guard that only
        writes a record when it lets something through cannot answer "did this
        ever fire?", which is the question that matters after an incident.
        """
        rid = _refusal_id(op, what)
        self._refusals[rid] = {"op": op, "args": args, "what": what,
                               "alternative": alternative}
        git = target or self.git
        self.audit.append(
            actor=self.actor, op=op, args=args, decision="refused",
            repo=str(getattr(git, "repo", "") or ""),
            head=git.head(), branch=git.branch(), tree=git.tree_state(),
            reason=reason, detail=f"[{rid}] {what}", alternative=alternative,
            run_id=self._own_run_id(op) if own_run else None,
            refusal_class=refusal_class,
        )
        return RefusalError(f"{what}\n\nINSTEAD: {alternative}",
                            alternative=alternative, refusal_id=rid)

    def _receipt(self, op: str, args: Any, decision: str, *, gates=None,
                 reason=None, detail=None, extra: Optional[dict] = None,
                 target: Optional[Git] = None, run_id: Optional[str] = None) -> dict:
        # ⚠ `run_id` TIES A TERMINAL ROW TO THE `started` ROW THAT OPENED IT. Needed once
        # an operation runs on a worker thread, because the receipt no longer arrives in
        # the call that requested it and `push_status` has to match them up. Optional, so
        # every synchronous caller is unaffected.
        # The audit must name the tree the operation actually touched. Recording the
        # main repo's HEAD for a `.claude-local` write would be a log that lies.
        git = target or self.git
        # ⛔⛔ CLIP THE DETAIL, NOT ONLY THE GATE RECORD. Measured 2026-09-04 after ZeroParadox
        # reported every commit receipt blowing the tool-result cap — eight times in one day,
        # each spilling to a file they then had to grep for `ok` and `head`:
        #
        #     total 79,300 chars   gates 8,364 (CLIPPED, working)   detail 68,954 (RAW)
        #
        # ⚠⚠ SO THE CLIP I ADDED EARLIER COVERED ONE COPY AND MISSED THE OTHER. `gates.output`
        # is bounded by `_clip`; `detail` carries the SAME pipeline output unclipped and is 87%
        # of the receipt. gitRobot never passes `--no-verify`, so the installed hook runs again
        # during `git commit` as the backstop and its whole run lands in `result.output`.
        #
        # ⚠ Bounded HERE rather than at each call site: `commit`, `push`, `merge` and the gate
        # paths all pass a subprocess's stdout as `detail`, so a fix at one caller would leave
        # the others to be discovered one incident at a time. `_clip` keeps head AND tail with a
        # visible elision marker — the tail is where a failing gate states its reason, which is
        # exactly what a caller reads a receipt for.
        if isinstance(detail, str):
            detail = _clip_output(detail)
        if run_id is None:
            run_id = self._own_run_id(op)
        record = self.audit.append(
            actor=self.actor, op=op, args=args, decision=decision, run_id=run_id,
            # ⚠ From the TARGET, exactly as head/branch/tree already are — see `audit.append`
            # for why a row that does not name its repository gets read as the other tree.
            repo=str(getattr(git, "repo", "") or ""),
            head=git.head(), branch=git.branch(), tree=git.tree_state(),
            gates=gates, reason=reason, detail=detail,
        )
        out = {"op": op, "decision": decision, "head": record["head"],
               "repo": record["repo"],
               "branch": record["branch"], "tree": record["tree"]}
        if gates:
            # `seconds`/`seconds_prices` added 2026-10-03; `.get` so a pre-2026-10-03 record
            # shape (no duration) renders None rather than raising
            out["gates"] = [{k: g.get(k) for k in ("phase", "ran", "passed", "exit_code",
                                                   "seconds", "seconds_prices")}
                            for g in gates]
        out.update(extra or {})
        # Bounded HERE, not at the fourteen call sites that fill `extra` with a raw
        # subprocess stdout -- see `_bound_receipt_output` for what that cost.
        return _bound_receipt_output(out)

    # =========================================================================
    # Tier 3 — reads. No gates, no audit, always available.
    # =========================================================================

    def read(self, op: str, args: Optional[Sequence[str]] = None,
             repo_mode: str = "main", worktree: Optional[str] = None) -> dict:
        """Run an allow-listed read-only git command.

        Unrecognised operations are REFUSED, not passed through: the allow-list
        is what makes "everything not yet classified" safe by default.

        ⚠⚠ `worktree=` ADDED 2026-09-03, AND ITS ABSENCE WAS A REAL GAP. `stage`, `unstage` and
        `commit` all gained a worktree target when worktrees became the sanctioned unit of work;
        `read` did not. So an agent could WRITE to a worktree through gitRobot and then had no
        sanctioned way to LOOK at it — ZeroParadox hit exactly that verifying the arc handshake:
        *"`git ls-files -v` is denied to me and `read` has no worktree parameter, so I cannot see
        the `S` flag directly. I did not work around it."* That refusal was correct and the gap
        was mine.

        ⭐ A MEDIATED SURFACE THAT CAN WRITE SOMEWHERE IT CANNOT READ PUSHES CALLERS TOWARD RAW
        GIT — which is the one outcome the whole design exists to prevent. The asymmetry, not the
        missing feature, is the defect.
        """
        args = list(args or [])
        if not op or not isinstance(op, str):
            raise UsageError("read requires a git subcommand, e.g. op='status'")
        if " " in op.strip():
            # A caller passing "status --porcelain" as one string is a common slip
            # and would silently miss the allow-list check on the flags.
            raise UsageError(
                f"pass the subcommand and its arguments separately: "
                f"read(op={op.split()[0]!r}, args={op.split()[1:]!r})"
            )
        bad = tiers.forbidden_token(args, op)
        if bad:
            raise self._refuse(
                "read", {"op": op, "args": args},
                f"{bad!r} redirects git to a different repository, work tree, hook path or "
                f"exec path, so the result would not describe the tree gitRobot guards.",
                "Drop the flag. gitRobot reads exactly one repository, configured at startup.", refusal_class="policy"
            )
        # Tier 1 first: a work-destroying op gets the refusal that says what it would destroy,
        # not the generic "not an allow-listed read". The allow-list below would also refuse it;
        # each layer is tested with the other one removed.
        self.guard_tier1(op, args, via="read")
        if not tiers.is_read(op, args):
            allowed = ", ".join(sorted(tiers.READ_OPS))
            elsewhere = tiers.MEDIATED_ELSEWHERE.get(op)
            if elsewhere:
                # It is available, just not here. Say which door, or the caller
                # goes looking for a way around the wall instead.
                alternative = (f"That operation is mediated, not forbidden — use "
                               f"{elsewhere}. `read` is the read-only surface.")
            elif op in tiers.ABSENT_BY_DESIGN:
                alternative = tiers.ABSENT_BY_DESIGN[op]
            else:
                alternative = (
                    f"Read operations available: {allowed}. If this is a MUTATION use the "
                    f"dedicated tool. If it is genuinely a read that belongs on the list, "
                    f"say so — the list is meant to grow deliberately, which is why an "
                    f"unclassified operation is refused rather than assumed safe.")
            raise self._refuse(
                "read", {"op": op, "args": args},
                f"{('git ' + op + ' ' + ' '.join(args)).strip()!r} is not an "
                f"allow-listed read.",
                alternative, refusal_class="allowlist"
            )
        # ⚠ Validated against the registered worktree set by `_target`, exactly as the write
        # paths are — a read aimed at an arbitrary directory would describe a tree gitRobot does
        # not guard, which is what `forbidden_token` above refuses in flag form.
        target = self._target(repo_mode, worktree)
        # ⚠ THE FLAG IS SET HERE, NOT INFERRED IN `run`. `gitio.Git` has no idea what a caller
        # means to do with the output; the op list that returns content lives with the op list.
        result = target.run([op, *args], byte_faithful=op in tiers.CONTENT_OPS)
        # ⛔⛔ A CONTENT OP RETURNS BYTES, NOT A TRANSCRIPT. `result.output` is a DISPLAY accessor —
        # its own docstring says "stdout and stderr joined" and it calls `.strip()` — so using it
        # for `show`/`cat-file` corrupted file content three ways at once: leading and trailing
        # whitespace stripped, stderr concatenated INTO the content, and `text=True` translating
        # CRLF to LF.
        #
        # ⚠⚠ MEASURED 2026-09-27 ON A REAL FILE, and this is a data-integrity bug rather than a
        # formatting nit: the blob is 167,794 bytes / `7dbd4741`, and this returned 167,793 /
        # `370c225c`. ONE BYTE — the trailing newline — so the reconstructed blob id differed. **In
        # a system whose entire identity model is (step, path, git_blob_id), a read that cannot
        # reproduce a blob is the founding defect with a tool wrapped around it.**
        #
        # ⭐ AND IT COST A PEER A TEST RUN AND AN APOLOGY THEY DID NOT OWE. The ZeroParadox session
        # substituted an approved checker build into a worktree via this op, computed `370c225c`,
        # and reported it as *"some transcoding artifact in how I copied the bytes"* on their side.
        # Their hash matched my measurement to the character. They flagged it anyway, against their
        # own interest in the argument they were making — which is the only reason it was found.
        #
        # ⚠ `output` IS NOT WRONG; IT IS A DISPLAY ACCESSOR ON A CONTENT PATH. Stripping and
        # joining are correct for a gate transcript, where a hook's verdict may land on either
        # stream — and `output` is used by every mutating receipt in this file. So the fix is
        # per-OP, not a change to `output`.
        #
        # ⛔ `stderr` GETS ITS OWN FIELD RATHER THAN BEING DROPPED. Discarding it would trade a
        # corruption bug for a blindness bug: a `show` that half-failed would return truncated
        # content with nothing to say so.
        if op in tiers.CONTENT_OPS:
            return {"op": op, "args": args, "worktree": worktree,
                    "exit_code": result.exit_code,
                    "output": result.stdout, "stderr": result.stderr,
                    "byte_faithful": True, "ok": result.ok}
        return {"op": op, "args": args, "worktree": worktree,
                "exit_code": result.exit_code,
                "output": result.output, "ok": result.ok}

    # ⭐⭐ IS MY JOB STILL RUNNING, OR IS IT WEDGED? Tim, 2026-09-21, after the ZeroParadox
    # session had twice concluded a live preflight was dead: *"Is that the kind of thing that
    # might actually make sense to make into a dedicated MCP endpoint? A way to be able to check
    # in and make sure that our jobs are done?"* — and then ruled EXTEND rather than mint, so the
    # facts land on the status a caller already reads instead of behind a tool they must know to
    # ask for.
    #
    # ⛔⛔ IT DELEGATES AND NEVER RE-DERIVES. `preflight_status` and `push_status` own the state
    # machines — six states and five, with `orphaned` vs `died` and the push's "may already have
    # published" all living there. A second reader of the same audit rows would be the second
    # copy of that logic, and the copy is what goes wrong: this repo already measured `status`
    # surfacing 19/19 beside a broken bar because it embedded one fact and re-derived another.
    #
    # ⚠ THE TRANSCRIPTS ARE DELIBERATELY NOT CARRIED. `status` is documented "cheap; call
    # freely" and a passed preflight's `gates` can run to thousands of characters. What a
    # check-in needs is state, age, and whether to worry; `detail_via` names the tool that has
    # the rest, so nothing here is a lossy copy of something.
    # ⛔⛔ THE STATE IN WHICH A RUN IS STILL CLAIMING TO WORK — AND IT IS ENUMERATED POSITIVELY
    # ON PURPOSE, AFTER THE FIRST DRAFT GOT IT WRONG IN THE MOST INSTRUCTIVE WAY.
    #
    # That draft listed the TERMINAL states and derived "still going" as everything else. Its
    # own comment then asserted that `died` and `orphaned` are never stuck — and the table did
    # not encode it, so a `died` run old enough reported `stuck: true`. **A guard whose
    # enforcement was ASSERTED rather than RUN**, caught by the test written beside it, which is
    # the whole argument for landing guards and their claims together.
    #
    # ⚠⚠ THE DERIVATION WAS THE BUG, NOT THE LIST. "Not terminal" quietly means *four* things
    # here — running, orphaned, died, and any state a future author adds — and only the first
    # is a run still asserting it is working. `died` and `orphaned` are CONCLUDED: no receipt
    # was ever written, but nothing is executing and nothing will change on its own, and their
    # remedies differ sharply (a dead push must not be retried before asking the remote; an
    # orphaned preflight simply re-runs). Naming the live state directly means a new state
    # added to either delegate defaults to NOT stuck, which is the safe direction: this field's
    # expensive failure is the false alarm, not the missed one.
    _FLIGHT_LIVE = {"preflight": ("running",), "push": ("running",), "merge": ("running",),
                    "commit": ("running",)}
    _CAP_PRICES = {
        "preflight": "the pre-push GATE PHASE, which is the whole of a preflight",
        "push": ("the entire `git push` subprocess — hook AND network — which is why it is not "
                 "the 1800s gate-phase budget"),
        "merge": ("`git merge --no-commit` (600s) + the pre-commit gate + `git commit` (600s), "
                  "the three bounded steps a merge runs in sequence"),
        "commit": ("the pre-commit gate + `git commit` (600s, which runs the installed hook "
                   "again) — the OLDEST running commit; others are in `runs`"),
    }

    @staticmethod
    def _elapsed_seconds(iso_ts: Optional[str]) -> Optional[int]:
        """Seconds from an ISO-8601 UTC stamp to now, or None if unparseable.

        ⛔ UTC ON BOTH SIDES, EXPLICITLY. This repo has already been bitten comparing a stored
        UTC value against a locally-resolved `date.today()` — at UTC-5/-6 the two disagree for
        five to six hours of every day. Every stamp this fleet writes carries `+00:00`, so the
        parse keeps the offset and `now` is taken with one.
        """
        if not iso_ts:
            return None
        try:
            started = datetime.fromisoformat(str(iso_ts))
        except (TypeError, ValueError):
            return None
        if started.tzinfo is None:
            # ⚠ A NAIVE STAMP IS NOT ASSUMED LOCAL AND IS NOT ASSUMED UTC EITHER — it is
            # refused. Guessing would produce an `elapsed` wrong by the offset and a `stuck`
            # derived from it, silently. Nothing this fleet writes is naive; if one appears,
            # the honest answer is that the age is unknown.
            return None
        return max(0, int((datetime.now(timezone.utc) - started).total_seconds()))

    def _flight_row(self, kind: str, answer: dict, cap: int) -> dict:
        """One operation's in-flight summary, computed from what the delegate returned."""
        state = str(answer.get("state") or "unknown")
        # ⚠ `started_at` on the non-terminal states; `ts` is the COMPLETION stamp on the
        # terminal ones and must never be read as a start — that is the WHEN-vs-WHOSE shape
        # this codebase keeps finding, in miniature.
        started_at = answer.get("started_at")
        elapsed = self._elapsed_seconds(started_at)
        live = state in self._FLIGHT_LIVE[kind]

        # ⛔⛔ THE DEFINITION, AND IT IS DELIBERATELY NARROW. Tim's ruling: true ONLY when there
        # is no terminal row AND the elapsed time exceeds the cap. `running` IS that conjunction
        # already — the delegates reach it only with a `started` row, no outcome row, and a live
        # worker thread — so `stuck` implies `running` and is checked against the state rather
        # than re-derived from the rows the delegates already read. A run that has concluded is
        # not stuck, a run inside its budget is not stuck, and a run whose age cannot be
        # established is not stuck either (an unknown age must not manufacture an alarm).
        #
        # ⚠⚠ THE COST OF GETTING THIS WRONG IS MEASURED, TWICE, SAME READER. 2026-09-02 and
        # 2026-09-21 the consumer concluded a live preflight was dead by enumerating processes
        # that could never have shown it — the second time it finished normally four minutes
        # after being declared dead. A `stuck` that fired early would have CONFIRMED that
        # wrong conclusion with an authoritative-looking field, which is worse than the silence
        # it replaces. It must be hard to trip and obvious when it trips.
        stuck = bool(live and elapsed is not None and elapsed > cap)
        row = {
            "state": state,
            "run_id": answer.get("run_id"),
            "started_at": started_at,
            "elapsed_seconds": elapsed,
            "stuck": stuck,
            # ⭐ NEVER A BARE NUMBER — the cap is quoted beside WHAT IT BOUNDS, because the two
            # caps here differ by a factor of two and the obvious guess picks the wrong one.
            "cap_seconds": cap,
            "cap_prices": self._CAP_PRICES[kind],
            "detail_via": f"{kind}_status()",
        }
        if stuck:
            row["note"] = (
                f"NO TERMINAL ROW AND {elapsed}s ELAPSED, past the {cap}s cap this run is "
                f"bounded by. The worker still reports alive, so this is not a stale lock — it "
                f"is a run that should have been killed by its own timeout and was not. "
                f"Read {kind}_status() for the transcript before restarting anything: a "
                f"restart loses the run and, for a push, the remote may already have the ref.")
        elif live and elapsed is None:
            # ⚠ SAY THAT THE AGE IS UNKNOWN RATHER THAN LET `stuck: false` CARRY IT. Absence is
            # never success here either: a false `stuck` on an unmeasurable run must not read
            # as "checked and fine".
            row["note"] = (
                f"state is {state!r} and its age could not be established, so `stuck` is "
                f"false for want of evidence rather than because this run was checked.")
        return row

    def in_flight(self) -> dict:
        """What this server is running right now, and whether it is past its budget."""
        return {
            "preflight": self._flight_row(
                "preflight", self.preflight_status(),
                # ⚠ A PREFLIGHT RUNS EXACTLY ONE PHASE — `gates.run("pre-push")` — so its
                # ceiling is that phase's budget, read from the same table the runner indexes.
                cap=gates_mod.PHASE_TIMEOUT["pre-push"]),
            "push": self._flight_row("push", self.push_status(), cap=PUSH_TIMEOUT),
            # ⭐ ADDED 2026-10-03 after a restart killed a merge nobody could see running. A
            # `died` merge is reported here too, in `state` — read it before restarting.
            "merge": self._flight_row(
                "merge", self.merge_status(),
                cap=600 + gates_mod.PHASE_TIMEOUT["pre-commit"] + 600),
            # ⭐ 2026-10-03, for consistency with merge: commit wrote no row until its end
            "commit": self._flight_row(
                "commit", self.commit_status(),
                cap=gates_mod.PHASE_TIMEOUT["pre-commit"] + 600),
        }

    def status(self) -> dict:
        """Tree, branch, unpushed count, and what would block a push right now."""
        blockers: list[str] = []
        tree = self.git.tree_state()
        branch = self.git.branch()
        unpushed = self.git.unpushed_count()

        # ⚠⚠ A FAILURE TO READ THE IN-FLIGHT STATE MUST RENDER AS ITS OWN STATE, NEVER AS
        # QUIET. `status` is the check-in surface, so an omitted block reads as "nothing is
        # running" — absence rendering as success, which is the bug this repo names first.
        # ⚠ It is caught and reported rather than raised because the rest of this answer is
        # still true and useful; losing the branch and the blockers to an unreadable audit
        # would be the wrong trade.
        try:
            in_flight = self.in_flight()
        except Exception as exc:                                    # noqa: BLE001
            in_flight = {"error": f"{type(exc).__name__}: {exc}",
                         "note": ("the in-flight state could NOT be read, so this answer says "
                                  "nothing about whether a preflight or push is running. Do "
                                  "not read it as idle — call preflight_status() and "
                                  "push_status() directly.")}
        if not self.gates.available():
            blockers.append("the gate pipeline is missing from this repo")

        # ⚠ `would_block_push` must be answered by THE THING THAT BLOCKS. It used to
        # report a preflight bit while push refused on something else entirely —
        # a status that says "clear" over a push that refuses is worse than no
        # status, because it sends the caller looking for a bug in the wrong system.
        inventory = None
        try:
            inventory = ledger_client.inventory(self.git.head(), "push",
                                                ledger_client.admission_for("push"))
            if inventory.get("admission_state") in ("EMPTY", "UNSET"):
                blockers.append("nothing gates a push: the admission set for 'push' is "
                                "empty, so promote a verdict type in config/admission.v1.json")
            elif not inventory.get("complete"):
                blockers.append(f"verdictLedger: {inventory.get('satisfied')}/"
                                f"{inventory.get('required')} admission keys satisfied "
                                f"for {self.git.head()[:12]} (TIP ONLY — see scope below)")
        except ledger_client.LedgerUnreachable as exc:
            # Reporting "clear" here would be the fail-open shape this system exists
            # to end — status must say it does not know.
            blockers.append(f"verdictLedger unreachable, so push WILL refuse: {exc}")
        except GitRobotError as exc:
            blockers.append(f"admission set unreadable, so push WILL refuse: {exc}")

        return {
            "repo": str(self.repo), "branch": branch, "head": self.git.head(),
            "tree": tree, "unpushed": unpushed,
            "gates_available": self.gates.available(),
            "inventory": inventory,
            # ⛔⛔ THIS FIELD IS TIP-SCOPED AND READ AS COMPLETE. Reported by ZeroParadox
            # 2026-09-05 and it is the most expensive tooling defect either of us found:
            # they read `would_block_push` as THE list of what blocks a push, healed the one
            # thing it named, ran a **27-minute preflight**, got it green, called push — and
            # were refused on ELEVEN intermediate commits this field had never mentioned.
            #
            # ⚠⚠ The docstring invited exactly that: *"the useful field: it tells you before
            # you try. Cheap; call freely."* It is complete FOR THE TIP and silent about the
            # RANGE, and a push publishes a range.
            #
            # ⚠ NOT FIXED BY WALKING THE RANGE HERE. That is `can_push`, which visits every
            # commit; doing it in `status` would break the cheap-call-freely contract that
            # makes this field worth having. **The honest fix is to name the scope and name
            # the question this one does not answer.**
            #
            # ⭐ ZeroParadox's second test, which this failed while passing the first:
            # *"can a caller tell what the ANSWER does not cover?"* A tool answering a
            # narrower question than its name implies is invisible to "can I construct a
            # correct call from this" — it answers cleanly, and about the wrong object.
            "would_block_push": blockers,
            "would_block_push_scope": "tip",
            # ⭐⭐ THE CHECK-IN. Delegated, never re-derived — see `in_flight` above for why
            # that distinction is load-bearing and for what `stuck` does and does not claim.
            "in_flight": in_flight,
            "range_question": (
                None if unpushed <= 1 else
                f"⚠ {unpushed} commits are unpushed and this field examined ONLY the tip. "
                f"A push publishes the whole range and every commit in it is gated. For the "
                f"range answer call verdictLedger can_push(rev_range='origin/{branch}..{branch}', "
                f"admission=requirements(action='push'), "
                f"commit_admission=requirements(action='commit'))."),
        }

    # =========================================================================
    # Tier 1 — refused outright.
    # =========================================================================

    def guard_tier1(self, op: str, args: Sequence[str], via: Optional[str] = None) -> None:
        """Raise if (op, args) destroys uncommitted work in the shared tree.

        ⛔ UNTIL 2026-10-09 NOTHING CALLED THIS. Its 18 tests exercised the classifier directly,
        so they passed while no entry point reached it; the work-destroying ops were refused on
        the real path only because `read`'s allow-list happens not to list them. Found by an
        outside adversarial review of the containment claims, not by this suite. `read` now
        calls it before the allow-list, so the two are independent layers and the refusal an
        agent sees is the one that names what would be lost and the safe alternative.
        `via` is the tool the caller actually used, so the audit row names that tool.
        """
        refusal = tiers.tier1_refusal(op, list(args))
        if refusal:
            what, alternative = refusal
            raise self._refuse(via or op, {"op": op, "args": list(args), "tier": 1},
                               what, alternative, refusal_class="policy")

    # =========================================================================
    # Tier 2 — mediated.
    # =========================================================================

    def stage(self, paths: Sequence[str], repo_mode: str = "main",
              worktree: Optional[str] = None) -> dict:
        """Stage NAMED paths. Bulk forms are refused on the main repository."""
        paths = [str(p) for p in (paths or [])]
        if not paths:
            raise UsageError("stage requires at least one path; there is no bulk form")
        target = self._target(repo_mode, worktree)
        nested = [p for p in paths if _first_segment(p) == BULK_ADD_EXEMPT_REPO]
        if nested and repo_mode == "main":
            raise self._refuse(
                "stage", {"paths": paths, "repo": repo_mode},
                f"{nested[0]!r} is inside {BULK_ADD_EXEMPT_REPO}, which is a SEPARATE "
                f"repository with its own remote. It must never become part of the "
                f"production repo — the two histories are deliberately disjoint.",
                f"Commit it in its own repo instead: "
                f"stage(paths=[…], repo_mode='{BULK_ADD_EXEMPT_REPO}') then "
                f"commit(..., repo_mode='{BULK_ADD_EXEMPT_REPO}') then "
                f"push(..., repo_mode='{BULK_ADD_EXEMPT_REPO}').", refusal_class="policy"
            )
        bulk = [p for p in paths if p in BULK_ADD_TOKENS]
        if bulk and repo_mode != BULK_ADD_EXEMPT_REPO:
            raise self._refuse(
                "stage", {"paths": paths, "repo": repo_mode},
                f"{bulk[0]!r} stages everything in the tree, including files this session "
                f"never touched. Background agents write to this checkout concurrently, and a "
                f"scratch probe reached permanent history exactly this way.",
                f"List the paths you actually changed: stage(paths=['a.lean','b.md']). "
                f"Use read(op='status') to see what is outstanding. (The {BULK_ADD_EXEMPT_REPO} "
                f"repository is exempt — bulk add is its documented flow — via "
                f"repo_mode='{BULK_ADD_EXEMPT_REPO}'.)", refusal_class="policy"
            )
        if bulk:
            # Only reachable for the exempt nested repo (guarded above). Normalised
            # to a single form so the audit records one thing, not six spellings.
            result = target.run(["add", "-A"])
        else:
            escaped = [p for p in paths if p.startswith("-")]
            if escaped:
                raise UsageError(
                    f"path {escaped[0]!r} looks like a flag; gitRobot passes paths only, "
                    f"never options, to git add")
            # `--` terminates options, so a file legitimately named like a flag is
            # still staged as a path and never re-read as one.
            result = target.run(["add", "--", *paths])
        if not result.ok:
            return self._receipt("stage", {"paths": paths, "repo": repo_mode,
                                "worktree": worktree}, "failed",
                                 detail=result.output, extra={"error": result.output},
                                 target=target)
        return self._receipt("stage", {"paths": paths, "repo": repo_mode,
                                      "worktree": worktree}, "allowed",
                             extra={"staged": paths}, target=target)

    def unstage(self, paths, reason=None, repo_mode: str = "main",
                worktree: Optional[str] = None) -> dict:
        """Remove NAMED paths from the index. The working tree is untouched.

        ⭐⭐ THE MISSING INVERSE OF A `stage` THAT WAS NEVER ONLY ABOUT INTENT.
        Raised by ZeroParadox 2026-08-29 and it is not a corner case: `batch.py
        precommit` records verdicts against the STAGED content, so three checkers
        exited 2 with "differs from HEAD in the worktree or index" until the files were
        staged, and the identical run then passed. **On this pipeline staging is a
        VERIFICATION step, not a statement of commit intent** — and until now there was
        no way back out of it. Any session that verifies more than it is ready to
        commit ended up with an index it could not narrow: a gate-exempt tooling change
        and a gated document could only be committed together or not at all.

        ⚠⚠ WHY NOT A `paths` PARAMETER ON `commit`, WHICH WAS THE OTHER CANDIDATE AND
        THE ONE ZeroParadox LEANED TOWARD. Measured before choosing:

            index tree (what the gate verified) : b6293d90
            commit tree (what a pathspec commit lands) : 2a1c180d

        `git commit -- <paths>` builds a TEMPORARY tree: staged content for the named
        paths, HEAD's content for everything else. So the commit does NOT carry the
        index tree, and verdictLedger records against `write-tree`. It would name a
        tree that never became a commit — §12-0-alpha's exact defect ("attesting to
        bytes that are not the ones being committed") returning through a new door, and
        it would destroy the property that a record made at the index basis SURVIVES
        the commit of that index. Clean-looking in the abstract, wrong for this system.

        ⚠ THE RISK CLASS IS GENUINELY DIFFERENT FROM TIER 1, and that is why this is
        allowed where `reset --hard` is not. Those are refused because they destroy
        UNCOMMITTED WORKING-TREE state that exists nowhere else. This cannot: measured,
        `index=v0 worktree=v2-WORKTREE` after unstaging a file staged at v1 and then
        edited. What it CAN discard is a staged INTERMEDIATE that differs from the
        worktree — above, `v1-STAGED` survives only as a dangling blob. A way-point,
        not the work, and git treats it the same way.

        ⚠ Named paths only, no bulk form, for the same reason `stage` refuses one:
        background agents write to this checkout concurrently, so "unstage everything"
        would clear entries this session never made.
        """
        paths = [str(p) for p in (paths or [])]
        if not paths:
            raise UsageError(
                "unstage requires at least one path; there is no bulk form. Naming "
                "them is the point — a bulk unstage would clear index entries this "
                "session never made, and background agents write to this checkout "
                "concurrently.")
        target = self._target(repo_mode, worktree)
        bulk = [p for p in paths if p in BULK_ADD_TOKENS]
        if bulk:
            raise self._refuse(
                "unstage", {"paths": paths, "repo": repo_mode},
                f"{bulk[0]!r} would clear the whole index, including entries this "
                f"session never staged. Background agents write to this checkout "
                f"concurrently.",
                "Name the paths you actually want out of the index: "
                "unstage(paths=['a.md'], reason='…'). read(op='status') shows what is "
                "staged.", refusal_class="policy"
            )
        escaped = [p for p in paths if p.startswith("-")]
        if escaped:
            raise UsageError(
                f"path {escaped[0]!r} looks like a flag; gitRobot passes paths only, "
                f"never options, to git restore")
        # `--staged` touches the INDEX ONLY. Without it this would be `git restore`,
        # which overwrites the working tree from the index and IS a Tier 1 destroy.
        # The flag is the whole difference and it is not a caller parameter.
        result = target.run(["restore", "--staged", "--", *paths], timeout=120)
        decision = "allowed" if result.ok else "failed"
        return self._receipt(
            "unstage", {"paths": paths, "repo": repo_mode, "worktree": worktree}, decision,
            reason=reason, detail=result.output,
            extra={"paths": paths, "output": result.output, "ok": result.ok},
            target=target)

    def commit(self, message_file: str, *, reason: Optional[str] = None,
               worktree: Optional[str] = None,
               repo_mode: str = "main", run_gate: bool = True,
               wait_seconds: Optional[float] = None) -> dict:
        """Commit the staged index, with the message read from a FILE.

        ``wait_seconds`` bounds how long THIS CALL waits, never the commit: past it the caller
        gets ``state: running`` and a ``run_id`` for ``commit_status``, and the commit carries on.
        None (the CLI and library callers) waits for the result.

        The message never travels as an argument. A commit message is prose: it
        contains newlines, quotes, backticks and non-ASCII, and every one of those
        is a quoting hazard on the way to a subprocess. A file has no such edge.

        The project's pre-commit pipeline is run FIRST, so a failing gate costs a
        report instead of a half-made commit. The installed hook then runs again
        during ``git commit`` as the backstop — gitRobot never passes
        ``--no-verify``, and there is no parameter that could.
        """
        path = Path(message_file)
        if not path.is_absolute():
            path = self.repo / path
        if not path.exists():
            raise UsageError(f"message file not found: {path}")
        message = path.read_text(encoding="utf-8").strip()
        if not message:
            raise UsageError(f"message file is empty: {path}")

        target = self._target(repo_mode, worktree)
        if not target.run(["diff", "--cached", "--quiet"]).exit_code:
            raise self._refuse(
                "commit", {"message_file": str(path), "repo": repo_mode,
                           "worktree": worktree},
                "nothing is staged, so this commit would be empty.",
                "stage(paths=[…]) the files you changed first; read(op='status') shows them.",
                reason=reason, target=target, refusal_class="operational"
            )

        # ⛔⛔ THE BACKSTOP: A COMMIT MAY NEVER CARRY A NON-ZERO ARC ROUND.
        # The tracked default is `round: 0`, and `--skip-worktree` normally makes a bumped round
        # unstageable outright. This covers the case that flag CANNOT cover: a worktree gitRobot
        # did not create, a checkout where the index flag was lost, or the main checkout, where
        # nothing "creates" the arc and so nothing seals it.
        #
        # ⚠ WHY IT IS WORTH A SECOND CONTROL. One committed non-zero round is inherited by EVERY
        # future arc, permanently, and it arrives from the TREE rather than from a stale local
        # file — so `gate_round.py`'s existing "base recorded X, HEAD is now Y" warning never
        # fires and the over-count it exists to catch becomes invisible. Cheap to prevent, very
        # expensive to notice.
        #
        # ⭐ IT LIVES HERE RATHER THAN IN A CHECKER because gitRobot is the CHOKE POINT: direct
        # git is denied by a PreToolUse hook, so every agent commit comes through this method. A
        # scanner in the verify bundle would have to remember to run and would buy a routing
        # round; this cannot be skipped.
        staged_round = self._staged_arc_round(target)
        if staged_round is not None and staged_round != 0:
            # ⚠⚠ SAY WHAT WAS READ AND WHERE, NOT "STAGED" — measured cost, 2026-09-03.
            # `_staged_arc_round` reads `git show :<path>`, the INDEX copy, which equals HEAD
            # whenever nothing is staged. So "is staged" was FALSE in the ordinary case, and it
            # sent ZeroParadox to look at a clean main checkout four times while the value came
            # from a SECOND `gate_round.json` inside `.claude-local` carrying round 5 from a
            # different arc. The refusal was correct; its message cost the diagnosis.
            #
            # ⭐ §3's rule about refusals naming the alternative has a sibling: a refusal must
            # name the OBJECT it read. "Staged" described a mechanism the caller could check and
            # find absent, which reads as a stale guard rather than a true one — and a caller who
            # concludes the guard is stale is a caller looking for a way around it.
            where = f"{repo_mode or 'main'}:{self._ARC_STATE}"
            raise self._refuse(
                "commit", {"message_file": str(path), "repo": repo_mode,
                           "worktree": worktree},
                (f"the index copy of {where} carries round={staged_round}, and the tracked copy "
                 f"must stay at 0. ⚠ This is read from the INDEX, so it fires whether or not you "
                 f"staged anything — a tracked file already at a non-zero round reads the same "
                 f"way." if staged_round >= 0 else
                 f"the index copy of {where} could not be read as a round — it is TRACKED but "
                 f"its index entry is unreadable, or its `round` is missing or not an integer. "
                 f"So the count this commit would publish is UNKNOWN, and an unknown count next "
                 f"to a cap fails closed. ⚠ This is NOT the same as the file being untracked, "
                 f"which stages no round and is allowed."),
                (f"⚠ CHECK THE REPO NAMED ABOVE — {repo_mode or 'main'} — not whichever tree "
                 f"you are looking at. There is a separate {self._ARC_STATE} per repo, and a "
                 f"clean main checkout tells you nothing about the one this read.\n"
                 f"If it is genuinely staged: unstage(paths=['{self._ARC_STATE}']).\n"
                 # ⛔⛔ THIS USED TO READ "reset it to 0 and commit that", WHICH TOLD THE CALLER
                 # TO DESTROY EVIDENCE. Reported by ZeroParadox 2026-09-03: they hand-wrote the
                 # file back to 0 to satisfy this guard, after an arc that had reached the BEDROCK
                 # CAP of five. The walk survived only because they chose to narrate it to Tim —
                 # and in their words, **"a permitted suppression that depends on the operator
                 # choosing to mention it is not a control."**
                 #
                 # ⚠⚠ The guard was right to refuse; the remedy it NAMED was the harmful one. A
                 # hand-written zero is byte-identical to a fresh arc. `gate_round.py reset` writes
                 # `reset_from`, so `show` announces that a cap was reached — permitted, but
                 # visible, which is the shape a sanctioned escape has to have.
                 f"⚠ If the TRACKED copy carries a non-zero round, clear it with "
                 f"`python tools/verify/gate_round.py reset` — NEVER by hand-writing 0. A "
                 f"hand-written zero is byte-identical to a fresh arc, so it ERASES the record "
                 f"that a cap was ever reached; `reset` writes `reset_from` and `show` announces "
                 f"it. A permitted route must stay visible.\n"
                 f"It is the ARC HANDSHAKE: a tracked default every worktree opens with, never a "
                 f"place to record this arc's progress. Its round stays local and dies with the "
                 f"worktree."),
                reason=reason, target=target, refusal_class="gate"
            )

        # ⭐ A COMMIT THAT IS RUNNING SAYS SO — Tim, 2026-10-03, "I like consistency" (merge got
        # this in 060c77f). Before it, a commit wrote its ONLY row at the end, so a gitRobot
        # restart's in-flight check could not see one: measured that day, the audit read idle
        # while a consumer `hooks.py pre-commit` ran as a gitRobot child. ⚠ NO LOCK, unlike merge:
        # concurrent commits in different worktrees are legitimate and routine. Every row this
        # call writes from here on carries `run_id` EXPLICITLY, so pairing never relies on order.
        # ⛔ ONE COMMIT PER TREE, since 2026-12-23. "No lock" above is about DIFFERENT trees. In
        # the same one, a caller whose request timed out retried, and the retry ran a second
        # pipeline beside the first over the same index. It is refused and given the first run's
        # id. Checked and claimed under one lock, so two calls cannot both find the tree free.
        args = {"message_file": str(path), "repo": repo_mode, "worktree": worktree}
        repo = str(getattr(target, "repo", "") or "")
        # `repo` is in the id because two worktrees can commit one message file at one HEAD at once
        run_id = _refusal_id("commit", f"{repo}|{path}|{target.head()}|{self.audit.count()}")
        with self._commits_lock:
            busy = next((k for k, v in self._commits_running.items() if v["repo"] == repo), None)
            if busy is None:
                self._commits_running[run_id] = {"started_at": _now_iso(), "repo": repo}
        if busy is not None:
            raise self._refuse(
                "commit", args,
                f"commit run {busy} is still running in this tree ({repo}). Nothing new was "
                f"started.",
                f"poll commit_status(run_id='{busy}') until its state is not 'running'. Call "
                f"commit again only if that run did not commit your work.",
                reason=reason, target=target, refusal_class="operational")

        def _run() -> dict:
            try:
                return self._commit_body(path, target, args, reason, run_id, repo_mode, run_gate)
            except RefusalError:
                raise                       # already on the audit, with the gate's output
            except Exception as exc:
                # No terminal row exists for this, so commit_status reads `died`; keep the cause
                # for a caller that is polling and will never see the exception itself.
                self._shared["commit_errors"][run_id] = f"{type(exc).__name__}: {exc}"
                raise
            finally:
                with self._commits_lock:
                    self._commits_running.pop(run_id, None)

        try:
            self.audit.append(
                actor=self.actor, op="commit", args=args, decision="started",
                repo=repo, head=target.head(),
                branch=target.branch(), tree=target.tree_state(), reason=reason, run_id=run_id,
                detail="commit started; a terminal commit row follows unless the process dies")
        except BaseException:
            with self._commits_lock:
                self._commits_running.pop(run_id, None)
            raise
        if wait_seconds is None:
            return _run()

        box: dict = {}

        def _worker() -> None:
            try:
                box["out"] = _run()
            except BaseException as exc:                                    # noqa: BLE001
                box["exc"] = exc            # re-raised below if the caller is still here

        thread = threading.Thread(target=callctx.run_in_thread_context(_worker),
                                  name=f"commit-{run_id}", daemon=True)
        thread.start()
        thread.join(wait_seconds)
        if "exc" in box:
            raise box["exc"]
        if "out" in box:
            return box["out"]
        return {"op": "commit", "decision": "started", "state": "running", "run_id": run_id,
                "repo": repo,
                "note": (f"NOT COMMITTED YET. The commit is still running after "
                         f"{wait_seconds:g}s and carries on without this call. Poll "
                         f"commit_status(run_id='{run_id}') for the result. Do not call commit "
                         f"again: it is refused while this run is live.")}

    def _commit_body(self, path: Path, target, args: dict, reason, run_id: str,
                     repo_mode: str, run_gate: bool) -> dict:
        worktree = args.get("worktree")
        gate_records = []
        if run_gate and repo_mode == "main":
            # ⚠⚠ THE GATE MUST RUN IN THE TREE BEING COMMITTED. `self.gates` is bound to the
            # MAIN checkout, so once `worktree` became targetable this would have verified the
            # main tree while committing the worktree's content — **the check and the act about
            # different objects**, which is the defect class this project has spent three days
            # removing, introduced by the fix for something else. Caught by a test that could
            # not find the pipeline, not by review.
            gates = self.gates if target is self.git else Gates(target.repo)
            gate = gates.run("pre-commit")
            gate_records = [gate.record()]
            if not gate.passed:
                self.audit.append(
                    actor=self.actor, op="commit",
                    args={"message_file": str(path), "repo": repo_mode,
                          "worktree": worktree},
                    # ⚠ And the receipt records the TARGET's head/branch/tree, not the main
                    # tree's. An audit row naming the wrong tree is a log that lies about where
                    # the work landed.
                    decision="refused", repo=str(getattr(target, "repo", "") or ""),
                    head=target.head(), branch=target.branch(),
                    tree=target.tree_state(), gates=gate_records, reason=reason,
                    detail="pre-commit gate did not pass", run_id=run_id, refusal_class="gate"
                )
                raise RefusalError(
                    f"the pre-commit gate did not pass, so nothing was committed.\n\n"
                    f"{gate.note or ''}\n{gate.output[-4000:]}",
                    alternative="Fix the findings above and call commit again. The gate is the "
                                "project's own pipeline; gitRobot does not have a way to skip it "
                                "and neither do you.",
                )

        if gate_records and gate_records[0].get("passed"):
            self._arm_attestation(run_id, target)
        try:
            result = target.run(["commit", "--file", str(path)], timeout=600,
                                env_extra=gates_mod.hook_provenance_env("commit", run_id))
        finally:
            self._disarm_attestation(run_id)
        decision = "allowed" if result.ok else "failed"
        return self._receipt(
            "commit", args, decision,
            gates=gate_records, reason=reason, detail=result.output,
            extra={"output": result.output, "ok": result.ok, "run_id": run_id},
            target=target, run_id=run_id,
        )

    # -- the pass attestation (Tim, 2026-10-03: "gitRobot vouches, in memory") ----------------

    _VERIFY_DIR = "tools/verify"

    def _verify_digest(self, target) -> Optional[str]:
        """sha256 over the WORKING-TREE bytes of every tracked file under tools/verify.

        ⚠ WORKING TREE, NOT INDEX, on purpose: both pipeline runs EXECUTE tools/verify from disk,
        so "the same checks ran" is a claim about disk bytes. The staged TREE id covers what is
        being committed; this covers what did the checking. None (never attest) if unreadable."""
        listing = target.run(["ls-files", "-z", "--", self._VERIFY_DIR])
        if not listing.ok:
            return None
        paths = sorted(p for p in listing.stdout.split("\0") if p)
        if not paths:
            return None
        h = hashlib.sha256()
        for rel in paths:
            try:
                data = (Path(target.repo) / rel).read_bytes()
            except OSError:
                return None
            h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
        return h.hexdigest()

    def _arm_attestation(self, run_id: str, target) -> None:
        tree = target.run(["write-tree"]).stdout.strip()
        digest = self._verify_digest(target)
        if not (tree and digest):
            return                      # nothing to vouch for: the hook runs in full
        with self._attest_lock:
            self._attestations[run_id] = {"target": target, "tree": tree, "verify": digest,
                                          "used": False, "armed_at": _now_iso()}

    def _disarm_attestation(self, run_id: str) -> None:
        with self._attest_lock:
            self._attestations.pop(run_id, None)

    def attest(self, run_id: str, tree: str) -> dict:
        """Did gitRobot's own pre-commit gate pass for EXACTLY this staged tree, in run `run_id`?

        ⭐ Tim, 2026-10-03: a commit ran the ~5-minute pipeline twice — gitRobot's gate, then the
        installed hook inside `git commit` (never --no-verify). The hook may skip its second run
        ONLY on a `yes` from here. The trust anchor is THIS PROCESS's memory, not a file.

        YES only when ALL hold: the run is armed (its gate passed and its `git commit` is in
        flight right now); the caller's tree == the tree the gate passed on == the target's
        write-tree NOW; tools/verify's working-tree bytes are unchanged since the gate; and the
        attestation is unused. SINGLE-USE. Every answer, yes or no, is AUDITED with its why —
        a yes skips blocking checks, so it must never be silent."""
        why, ok, target = None, False, None
        with self._attest_lock:
            a = self._attestations.get(run_id)
            if a is None:
                why = "no armed attestation for this run (unknown run, gate did not pass, or the commit already returned)"
            elif a["used"]:
                why = "this attestation was already used — single-use"
            elif tree != a["tree"]:
                why = "the caller's tree differs from the tree the gate passed on"
            else:
                target = a["target"]
                a["used"] = True        # consume BEFORE the slower re-checks; never reuse
        if target is not None:
            now_tree = target.run(["write-tree"]).stdout.strip()
            if now_tree != tree:
                why = "the staged tree changed since the gate ran"
            elif self._verify_digest(target) != a["verify"]:
                why = "tools/verify changed on disk since the gate ran"
            else:
                ok = True
        self.audit.append(
            actor=self.actor, op="attest", args={"run_id": run_id, "tree": tree},
            decision="allowed" if ok else "refused",
            repo=str(getattr(target or self.git, "repo", "") or ""),
            head=(target or self.git).head(), branch=(target or self.git).branch(),
            tree=(target or self.git).tree_state(), run_id=run_id,
            detail=("YES: gate passed for this exact tree and tools/verify; the hook may skip its "
                    "second run" if ok else f"NO: {why}"), refusal_class=None if ok else "gate")
        return {"ok": True, "op": "attest", "attested": ok, "run_id": run_id, "tree": tree,
                "why": None if ok else why,
                "attested_prices": ("gitRobot's OWN pre-commit gate passed in this run, for this "
                                    "exact staged tree, with tools/verify byte-identical on disk. "
                                    "Single-use. NOT a verdict, NOT a ledger record.")}

    def commit_status(self, run_id: Optional[str] = None) -> dict:
        """running / concluded / died / none — one run by id, or the commit half of `in_flight`.

        With `run_id` the answer is about that run only. `concluded` is NOT success: read
        `decision` (allowed / refused / failed); `output` is the transcript that explains it.

        ⚠ Commits may run CONCURRENTLY, so `running` reports the OLDEST live one (the one a
        `stuck` cap applies to) plus `running_count` and every run. `died` = the latest commit
        `started` row has no row carrying its run_id and no live call — the server died or the
        call raised mid-commit."""
        with self._commits_lock:
            live = dict(self._commits_running)
        if run_id is not None and run_id in live:
            return {"state": "running", "run_id": run_id, **live[run_id]}
        if live and run_id is None:
            oldest = min(live.items(), key=lambda kv: kv[1]["started_at"])
            return {"state": "running", "run_id": oldest[0],
                    "started_at": oldest[1]["started_at"], "running_count": len(live),
                    "runs": [{"run_id": k, **v} for k, v in sorted(live.items())]}
        if run_id is not None:
            started = next(iter(self.audit.rows(
                {"op": "commit", "decision": "started", "run_id": run_id}, limit=1)), None)
            if started is None:
                raise UsageError(f"no commit run {run_id!r} is on record. Pass the run_id that "
                                 f"commit returned, or omit it for the latest commit.")
        else:
            started = self.audit.last_where(op="commit", decision="started")
        if started is None:
            last = self.audit.last_where(op="commit")
            return {"state": "concluded" if last else "none",
                    "decision": (last or {}).get("decision"), "ts": (last or {}).get("ts")}
        rid = started.get("run_id")
        done = next((r for r in self.audit.rows({"op": "commit", "run_id": rid}, reverse=True)
                     if r.get("decision") != "started"), None)
        if done:
            gates = done.get("gates") or []
            output = done.get("detail")
            if done.get("decision") == "refused" and gates:
                output = "\n".join(str(t) for g in gates
                                   for t in (g.get("note"), g.get("output")) if t) or output
            return {"state": "concluded", "run_id": rid, "decision": done.get("decision"),
                    "ts": done.get("ts"), "started_at": started.get("ts"),
                    "repo": done.get("repo"), "head": done.get("head"),
                    "branch": done.get("branch"), "output": output,
                    "gates": [{k: v for k, v in g.items() if k != "output"} for g in gates]}
        error = self._shared["commit_errors"].get(rid)
        return {"state": "died", "run_id": rid, "started_at": started.get("ts"),
                **({"error": error} if error else {}),
                "repo": started.get("repo"),
                "note": "a commit started and never wrote a terminal row — the server died or the "
                        "call raised mid-commit. Check that tree's HEAD and index before retrying: "
                        "`git commit` may or may not have landed."}

    # -- push, and the response window ----------------------------------------

    def _admission_at_tip(self, head: str) -> dict:
        """The ledger's admission answer for THIS HEAD, for `preflight` to report beside its own.

        ⭐⭐ THE SECOND HALF OF TIM'S 2026-09-26 RULING. The first half was a disclosure saying
        preflight does not consult the admission set; this is preflight consulting it. The
        disclosure stays, because what it warns about is still true of `passed` — and it is now
        narrower: the tip-vs-range half remains, since this prices THE TIP and a push publishes a
        RANGE.

        ⛔⛔ IT IS A SEPARATE FIELD AND `passed` IS UNTOUCHED. Tim's call, and the reason is in
        this repo's history rather than in taste: `passed` is what the consumer's hook and scripts
        branch on, and CLAUDE.md requires a value a live consumer dispatches on to change
        client-first and coordinated. The one time that discipline was skipped, flipping `isError`
        unilaterally was measured to collapse every structured refusal the consumer received into
        `None`.

        ⚠⚠ AND IT REPORTS RATHER THAN REFUSES, WHICH IS THE OTHER HALF OF THE SAME ARGUMENT. A
        preflight that started refusing on admission would change what a green MEANS for a caller
        mid-arc — and `preflight` is advisory by construction: it exists so the findings arrive
        while you can still act on them. The refusal already lives in `can_push`, which is the
        authority. Two things must not both be the authority.

        ⛔ ABSENCE IS NEVER SUCCESS, so every failure mode here gets its own named state rather
        than an omission or a cheerful default. An unreachable ledger is the one that matters:
        `preflight` previously had no ledger dependency at all, so a silent `None` would read as
        "nothing to report" on the exact surface that has produced three false greens.
        """
        try:
            inv = ledger_client.inventory(head, "push", ledger_client.admission_for("push"))
        except ledger_client.LedgerUnreachable as exc:
            return {"state": "UNKNOWN", "why": f"verdictLedger unreachable: {exc}",
                    "would_push_be_allowed_at_this_tip": None,
                    "note": "NOT a pass. The admission set could not be read, so this preflight "
                            "says nothing about whether a push is allowed — and a push will "
                            "refuse while the ledger is unreachable. Retry when it answers."}
        except GitRobotError as exc:
            return {"state": "UNKNOWN", "why": f"admission set unreadable: {exc}",
                    "would_push_be_allowed_at_this_tip": None,
                    "note": "NOT a pass. gitRobot could not read its own admission set, so it "
                            "cannot say what gates a push. A push will refuse until this reads."}
        state = inv.get("admission_state")
        complete = bool(inv.get("complete"))
        return {
            "state": state,
            "would_push_be_allowed_at_this_tip": complete,
            "required": inv.get("required"), "satisfied": inv.get("satisfied"),
            # ⚠ The step lists, so a caller learns WHAT to run rather than only that something
            # is owed — the difference between a blocker and a remedy.
            "missing": inv.get("missing_steps") or inv.get("missing"),
            "stale": inv.get("stale_steps") or inv.get("stale"),
            # ⛔⛔ THE TIP-VS-RANGE CAVEAT SURVIVES THIS FIX AND MUST BE SAID HERE TOO. Consulting
            # the admission set closed one of the two gaps, not both: this prices THE TIP, and a
            # push publishes a RANGE. The 2026-09-05 instance cost a 27-minute preflight that went
            # green and then refused on ELEVEN intermediate commits, and that failure is still
            # available through this field alone.
            "scope": ("THE TIP ONLY. A push publishes a RANGE, and an intermediate commit can "
                      "block a push this field calls clear — measured 2026-09-05, eleven of them "
                      "after a green preflight. For the push answer: "
                      "can_push(rev_range='origin/<branch>..<branch>')."),
            "authority": ("DISCLOSURE, NOT A GATE. can_push is what refuses a push; this reports "
                          "what the ledger says at this tip so a caller is not left inferring it "
                          "from a gate-pipeline result that never asked."),
        }

    def preflight(self, *, reason: Optional[str] = None, wait: bool = False) -> dict:
        """Start the pre-push pipeline WITHOUT pushing, and record the verdict.

        ⚠ This exists because a gate that runs during the push has a zero-length
        response window: the push completes in the same invocation, so the advice
        arrives after the irreversible act. Splitting the verdict from the act is
        the whole point — you get the findings while you can still act on them.

        ⚠⚠ IT RETURNS IMMEDIATELY AND RUNS IN THE BACKGROUND, and that is not a
        convenience. Measured 2026-08-22: this pipeline takes ~155s on the real
        repository. Held open, it outlives BOTH limits above it — the caller's
        ~120s call window, and (the one that actually bit) the process
        supervisor's 30s health poll, which saw the server unresponsive, declared
        it Down, and killed the run mid-flight. A long synchronous call here is
        not slow, it is self-destroying.

        So: a ``started`` row is written first, the pipeline runs on a worker
        thread, and the verdict is appended when it lands. Poll with
        ``preflight_status()``. ``wait=True`` blocks to completion — for the CLI,
        which has neither of those limits.

        A passing preflight is bound to the HEAD it ran against, so it cannot be
        reused across a later commit. Same idea as the project's existing
        clearance-lock-keyed-to-HEAD pattern.
        """
        head = self.git.head()
        # ⛔⛔ THE REFS THE HOOK WOULD GET FROM GIT. Without them the consumer's pre-push
        # pipeline computes an EMPTY scope and every leg passes vacuously — measured
        # 2026-09-15, `passed` at a HEAD whose push failed on 76 files eighteen minutes later.
        # See Gates.push_refs.
        branch = self.git.branch()
        # ⚠ DETACHED READS AS THE LITERAL STRING "HEAD", not as absent: `branch()` is
        # `rev-parse --abbrev-ref HEAD`. Testing only for falsiness let a detached HEAD through
        # and would have fed the hook `refs/heads/HEAD` — a ref no push will ever send.
        if not branch or branch == "HEAD":
            raise self._refuse(
                "preflight", {},
                "HEAD is detached, so there is no branch whose push scope could be judged.",
                "Check out the branch you intend to push (`read(op='branch')` lists them) and "
                "run preflight again. A preflight with no branch would hand the pipeline no "
                "refs, and a pipeline with no refs reports every check green over an empty "
                "scope — which is what this refusal exists to prevent.",
                reason=reason, refusal_class="operational"
            )
        remote_head = self.git.run(["rev-parse", "--verify", "--quiet",
                                    f"origin/{branch}"])
        remote_sha = remote_head.output.strip() if remote_head.ok else ""
        push_refs = self.gates.push_refs(branch, head, remote_sha or None)
        running = self.preflight_status()
        if running.get("state") == "running":
            raise self._refuse(
                "preflight", {}, "a preflight is already running for this store.",
                "Wait for it and poll preflight_status(). Starting a second run would "
                "spend the pipeline twice and leave two verdicts racing for the same HEAD.",
                reason=reason, refusal_class="operational"
            )

        run_id = _refusal_id("preflight", f"{head}|{self.audit.path}|{self.audit.count()}")
        self.audit.append(
            actor=self.actor, op="preflight", args={}, decision="started",
            repo=str(getattr(self.git, "repo", "") or ""),
            head=head, branch=self.git.branch(), tree=self.git.tree_state(),
            reason=reason,
            # ⚠ THE SCOPE IS ON THE ROW, so a later reader can tell WHAT was judged. A
            # preflight that judged nothing must not be indistinguishable from one that
            # judged the push.
            detail=f"pre-push preflight started; refs fed to the hook: {push_refs.strip()}",
            run_id=run_id,
        )

        def _run() -> dict:
            gate = self.gates.run("pre-push", stdin=push_refs,
                                  env_extra={**gates_mod.hook_provenance_env("preflight", run_id),
                                             **self._admission_env("push")})
            admission = self._admission_at_tip(head)
            self.audit.append(
                actor=self.actor, op="preflight", args={},
                decision="allowed" if gate.passed else "failed",
                repo=str(getattr(self.git, "repo", "") or ""),
                head=head, branch=self.git.branch(), tree=self.git.tree_state(),
                gates=[gate.record()], reason=reason,
                detail="pre-push preflight finished", run_id=run_id,
            )
            return {"op": "preflight", "run_id": run_id, "head": head,
                    "passed": gate.passed, "exit_code": gate.exit_code,
                    # ⛔ ON EVERY PATH INCLUDING THE PASS, because the pass is the one that
                    # gets misread. See PREFLIGHT_SCOPE.
                    "passed_prices": PREFLIGHT_SCOPE,
                    # ⭐⭐ THE SECOND HALF OF TIM'S 2026-09-26 RULING, AND IT IS A NEW FIELD
                    # RATHER THAN A CHANGE TO `passed` ON PURPOSE. `passed` is a value the
                    # consumer's hook and scripts branch on; CLAUDE.md requires that kind of
                    # change to be coordinated CLIENT-FIRST — the same discipline `isError` and
                    # `state` were handled under, after a unilateral flip was measured to
                    # collapse every structured refusal the consumer received into `None`.
                    # ⚠ So `passed` still means exactly "the gate pipeline passed", and this
                    # answers the question a caller was actually asking.
                    "admission_at_tip": admission,
                    "note": gate.note, "output": gate.output[-8000:]}

        if wait:
            return _run()
        thread = threading.Thread(target=callctx.run_in_thread_context(_run),
                                  name=f"preflight-{run_id}", daemon=True)
        thread.start()
        return {"op": "preflight", "run_id": run_id, "head": head, "state": "running",
                # ⚠ STATED AT START TOO, not only in the post-mortem: a caller who is told what
                # a run will price BEFORE it spends 25 minutes can go get the other answer in
                # parallel rather than discovering the gap afterwards.
                "passed_prices": PREFLIGHT_SCOPE,
                # what the hook is judging, in the caller's hand before the run lands
                "push_refs": push_refs.strip(),
                "range": (f"{remote_sha[:12]}..{head[:12]}" if remote_sha
                          else f"{branch} (new on the remote)"),
                # ⚠ THE BUDGET IS PUBLISHED AT START, NOT ONLY IN THE POST-MORTEM. A caller
                # polling a long run cannot tell "still going" from "hung" without knowing
                # what the cap is, and it lives in a module constant nobody outside this
                # process can read. ZeroParadox asked for exactly this after pre-push crossed
                # 1800s: "a caller who does not know the budget cannot tell timed out from
                # still going."
                "gate_timeout_seconds": gates_mod.PHASE_TIMEOUT,
                "note": "the pipeline runs in the background; poll preflight_status(). "
                        "push stays refused until it lands green for this HEAD. Gate budgets "
                        f"are {gates_mod.PHASE_TIMEOUT} seconds — a BUILT-IN CONSTANT in "
                        "gitRobot's core/gates.py, not policy and not configurable."}

    def preflight_status(self) -> dict:
        """The state of the latest preflight for the current HEAD.

        ``running`` / ``passed`` / ``failed`` / ``died`` / ``none``. ``died`` is
        the one worth having: a ``started`` row whose run never wrote an outcome
        and whose pid is no longer this process is an interrupted run, and saying
        so is the difference between "it failed" and "it never ran".
        """
        head = self.git.head()
        started = self.audit.last_where(op="preflight", head=head, decision="started")
        if started is None:
            return {"state": "none", "head": head}
        run_id = started.get("run_id")
        for record in self.audit.rows({"run_id": run_id}, reverse=True):
            if record.get("decision") in ("allowed", "failed"):
                gates = record.get("gates")
                # ⛔ THE SURFACE THE CONSUMER ACTUALLY READ WHEN IT CONCLUDED "PASSED 21/21".
                # A scope note on preflight() and silence here would be the half-applied guard
                # shape the 2026-09-22 freeze caveat already cost us.
                out = {"passed_prices": PREFLIGHT_SCOPE,
                       "state": "passed" if record["decision"] == "allowed" else "failed",
                       "head": head, "run_id": run_id, "ts": record["ts"],
                       "gates": gates}
                if out["state"] == "failed":
                    # ⭐⭐ A TIMEOUT IS NOT A VERDICT, AND `state` ALONE COULD NOT SAY WHICH.
                    # Reported by ZeroParadox 2026-09-07: pre-push crossed the 1800s cap and
                    # `preflight_status` returned `state: "failed"` with the only evidence —
                    # exit 124, "gate timed out after 1800s" — buried in `gates[0].note`. The
                    # ledger said ALLOWED with 0 blocking and their own prepush said PASS: the
                    # gate was GREEN and the clock ran out. A caller branching on `state` reads
                    # that as "the gate refused you", which is the opposite fact.
                    #
                    # ⚠ ADDITIVE ON PURPOSE. `state` KEEPS the value "failed" — a timeout did
                    # fail to produce a verdict, and changing the vocabulary a live consumer
                    # branches on is a coordinated change, not a unilateral one. This adds the
                    # discriminator beside it. Promoting it to its own `state` is the follow-up
                    # and it goes client-first, exactly like `isError` did.
                    #
                    # ⚠ 124 is the shell's timeout convention AND what `gates.py` stamps on
                    # `TimeoutExpired`. A gate that genuinely exits 124 on its own would be
                    # misread here — no measured case, and named so the next reader can check.
                    timed_out = [g for g in (gates or []) if g.get("exit_code") == 124]
                    out["failure_kind"] = "timeout" if timed_out else "verdict"
                    out["gate_timeout_seconds"] = gates_mod.PHASE_TIMEOUT
                    if timed_out:
                        out["note"] = (
                            f"THE CLOCK RAN OUT — this is NOT a gate refusal. "
                            f"{len(timed_out)} gate(s) hit the cap: "
                            f"{', '.join(g.get('phase') or '?' for g in timed_out)}. "
                            f"Budgets are {gates_mod.PHASE_TIMEOUT} seconds, a BUILT-IN "
                            f"CONSTANT in gitRobot's core/gates.py — not policy, not "
                            f"configurable, and reported here so a caller can tell "
                            f"'timed out' from 'still going' without reading source.")
                # ⛔⛔ THE SAME DEFECT AS THE RECEIPT CLIP, ONE PATH OVER, AND IT WAS MINE
                # FOR TWO HOURS. `_bound_receipt_output` bounds everything that goes
                # through `_receipt` -- and `preflight` and `preflight_status` do NOT call
                # `_receipt`. They build a plain dict, so `d6b3bdb`'s "bounded centrally"
                # claim did not reach the one path the consumer actually exercises before
                # every push.
                #
                # ⚠ MEASURED 2026-09-09: on a PASSED preflight this returned each gate's
                # `output` at the full `_clip` budget -- 8000 characters of "ok … ok … ok"
                # per gate, to say the pipeline passed. Bounded, so not the 147,922-byte
                # class, but the same argument: on a pass the transcript answers a question
                # nobody asked, and `passed` / `exit_code` already answer the one they did.
                #
                # ⭐ NARROWED ONLY WHEN THE STATE IS `passed`. A failure keeps the full
                # head+tail clip, because that is when the text is the entire point -- and
                # a TIMEOUT keeps it too, since `failure_kind` distinguishes them and the
                # gate output is how a reader tells a slow gate from a stuck one.
                if out["state"] == "passed":
                    out["gates"] = [
                        dict(g, output=_narrow_passing_output(g["output"]),
                             output_bytes=len(g["output"]),
                             output_truncated=len(_narrow_passing_output(g["output"]))
                                              != len(g["output"]))
                        if isinstance(g.get("output"), str) else g
                        for g in (gates or [])
                    ]
                return out
        # ⭐⭐ THREE STATES, AND THE OLD `or` COLLAPSED TWO OF THEM. This read
        # `if alive or started.get("pid") == os.getpid(): running`, so once the audit row had
        # been written by THIS process the answer was "running" whether or not any worker
        # existed. A thread that died while the process lived reported `running` FOREVER, with
        # no owner and no way for a caller to tell it from work in flight.
        #
        # ⭐ ZeroParadox's framing, 2026-09-02: **"`preflight_status` reports the LOCK, and I
        # asked it about the PIPELINE."** Two different objects, one answer — the same
        # check-and-claim-are-about-different-objects shape this codebase keeps finding.
        #
        # ⚠ THE NIGHT IT WAS REPORTED THE PIPELINE WAS GENUINELY ALIVE and the alarm was
        # false — a stale `running` was inferred from a bad process count. The defect is real
        # anyway, and it is the reason neither of us could settle the question without
        # enumerating processes by hand.
        alive = any(t.name == f"preflight-{run_id}" and t.is_alive()
                    for t in threading.enumerate())
        if alive:
            return {"state": "running", "head": head, "run_id": run_id,
                    "started_at": started["ts"],
                    # ⚠ Same reason as the start receipt: this is the state where a caller
                    # most needs the cap, because it is the one where waiting is the question.
                    "gate_timeout_seconds": gates_mod.PHASE_TIMEOUT,
                    # ⛔⛔ SAY WHAT THE WORKER *IS*, BECAUSE THE OBVIOUS CHECK CANNOT SEE IT AND
                    # HAS NOW PRODUCED A FALSE ALARM TWICE. 2026-09-02 and again 2026-09-21,
                    # same reporter, same inference: `Get-Process` filtered to python/lean/lake
                    # returned zero matches, and `running` was read as a stale lock over a dead
                    # run. Both times the pipeline was genuinely alive and finished normally —
                    # the second time 4 minutes after being declared dead, in 15.5 minutes total.
                    #
                    # ⚠⚠ THE WORK IS A THREAD IN THIS PROCESS, NOT A PROCESS. That is exactly
                    # why the liveness test above enumerates THREADS. Process enumeration is not
                    # a weaker check here, it is an answer to a different question — and its
                    # zero is indistinguishable from a real absence, so a careful operator
                    # measures six times and concludes wrongly with full rigour.
                    #
                    # ⭐ A caller who cannot see the worker will go looking for it. Telling them
                    # where it lives costs one field and removes the entire class.
                    "worker": (
                        f"thread 'preflight-{run_id}' inside THIS gitRobot process "
                        f"(pid {os.getpid()}). ⚠ It is NOT a separate process: enumerating "
                        f"python/lean/lake processes will NOT show it, and finding none does "
                        f"not mean the run is dead. Subprocesses it spawns are transient, so a "
                        f"sample between them also shows nothing. This field IS the liveness "
                        f"answer — if the thread were gone you would be reading `orphaned` or "
                        f"`died`, not `running`.")}
        if started.get("pid") == os.getpid():
            # ⚠⚠ OUR PROCESS, NOT OUR THREAD. Nothing is executing and nothing will ever write
            # the verdict, so a caller told `running` waits for an event that cannot arrive.
            # Naming it ORPHANED is what makes re-running a legitimate remedy rather than a
            # guess about whether a lock is stale.
            return {"state": "orphaned", "head": head, "run_id": run_id,
                    "started_at": started["ts"],
                    "note": "this process started the run and its worker thread is gone, so no "
                            "verdict will ever be written. Nothing is executing — this is not a "
                            "lock you are waiting on. Re-run preflight()."}
        # ⚠ A DIFFERENT PROCESS OWNS IT AND WE CANNOT SEE ITS THREADS. Thread liveness is
        # process-local, so "it is dead" and "I cannot observe it from here" are different
        # claims; this branch is the second wearing the first's name, and the note says so
        # rather than letting a restart-survivor read as a corpse.
        return {"state": "died", "head": head, "run_id": run_id,
                "started_at": started["ts"],
                "started_pid": started.get("pid"),
                "note": "the run was started by a process that is not this one and never "
                        "recorded a verdict — most likely killed mid-flight by a restart. "
                        "⚠ Thread liveness cannot be read across processes: if that pid is "
                        "still alive the run may be too. Check the pid before re-running."}

    def push(self, branch: str, *, commit: Optional[str] = None,
             reason: Optional[str] = None,
             repo_mode: str = "main", wait: bool = True) -> dict:
        """Push a branch. On the main repo, only if verdictLedger says so.

        ``commit`` publishes the branch only UP TO that commit id and holds back what is above
        it (Tim, 2026-12-29). Local refs and the working tree do not move. It is a commit id and
        never a refspec: `_resolve_push_commit` decides what is accepted, the ledger is asked
        about the range ending at THAT commit, and gitRobot builds the refspec itself, unforced.
        ⚠ The pre-push hook receives the right range on stdin, but anything in it that reads
        HEAD or the working tree still sees the held-back commits. The ledger answer is what
        speaks for the pushed commit.

        ⚠⚠ THE GIT PUSH RUNS ON A WORKER THREAD AND THIS RETURNS A ``run_id``. Poll
        ``push_status()``. `preflight` has had this shape since 2026-08-22 and its
        docstring argues for it in terms; `push` did not, and on 2026-08-30 that cost
        a real push. Measured: the MCP client abandons the call at **300s**, this
        method capped git at **900s**, and the pre-push hook — which is the backstop,
        so it always runs — took **1498s on 2026-08-30**. The sanctioned route was
        unreachable by ~5x, and BOTH ceilings were below the floor, so raising one
        would have fixed nothing.

        ⭐ AND THE CAUSE IS WORTH KEEPING: the pipeline got slower BECAUSE the routing
        control was repaired the same night (`RLY41-1` — it stopped inheriting a red
        baseline and started constructing one, at the price of extra `prepush` runs).
        **A control we made honest became, by the same change, expensive enough that
        the compliant path stopped working.** Nobody decided to cheat; every honest
        route closed at once, which is how a bypass gets invented. **The cost of a
        control is part of the control**, and it was not priced. ZeroParadox's
        framing, and it is the durable lesson here rather than the timeout number.

        ⚠ WHAT STAYS SYNCHRONOUS, DELIBERATELY: every refusal — branch shape, missing
        reason, and the ledger inventory. A caller must learn "this push is not
        allowed" from the call it made, not from a later poll. Only the irreversible
        act itself is backgrounded.

        ⚠⚠ A DIED PUSH IS NOT LIKE A DIED PREFLIGHT, AND `push_status` SAYS SO. A
        preflight that dies changed nothing; a push that dies MAY ALREADY HAVE
        PUBLISHED. The remote is the only authority on that, so the ``died`` state
        names `ls-remote` as the check rather than implying nothing happened.

        ⚠ ``wait`` DEFAULTS TO **True**, AND THE DEFAULT SITS HERE DELIBERATELY. The 300s
        ceiling is a property of the MCP TRANSPORT, not of pushing, so the MCP tool is the
        one that opts out (``wait=False``) and everything else — the CLI, tests, any
        script — keeps a call that returns the real outcome. Defaulting to async would
        have made every existing caller report success for a push that had not happened
        yet, which is exactly the confusion the ``started`` decision exists to prevent.

        THE ONLY PRECONDITION IS THE LEDGER'S INVENTORY FOR THE EXACT HASH BEING
        PUSHED. There is deliberately no second route. A preflight bit used to sit
        here too, and on 2026-08-23 the bit said pass while the ledger said 0/19 —
        when two mechanisms answer one question, the weaker one is the one that
        lets things through. `preflight` still runs the pipeline, but running the
        checks and deciding whether they passed are different jobs, and only the
        ledger does the second.

        ``repo_mode='.claude-local'`` pushes that nested repository to its own
        remote instead. It is a genuinely separate repo with a separate history, no
        gate pipeline and no verdicts, so no inventory is required there — demanding
        one would make the operation permanently unreachable rather than safe. The
        reason and the audit row still apply: those are about accountability, not
        about the gate.

        There is no force, no lease, no upstream override and no ``--no-verify``:
        the tool surface has no parameter that reaches any of them, so the
        installed pre-push hook runs as the backstop on every push gitRobot makes.
        """
        target = self._target(repo_mode)
        if not branch or not isinstance(branch, str):
            raise UsageError("push requires a branch name")
        args = {"branch": branch, "repo": repo_mode}
        if branch.startswith("-") or branch.startswith("private/"):
            raise self._refuse(
                "push", args,
                f"{branch!r} is not a pushable branch name here "
                f"(private/* never reaches a remote; a leading '-' is a flag, not a branch).",
                "Push the working branch by name, e.g. push(branch='illustrated').",
                reason=reason, target=target, refusal_class="policy"
            )
        # ⛔⛔ `branch` IS PASSED TO `git push origin <branch>` AS A REFSPEC, AND REFSPEC SYNTAX IS
        # A FORCE FLAG IN DISGUISE. Measured 2026-10-09 by the restriction-verification harness:
        # push(branch='+illustrated') with the ledger allowing FORCE-PUSHED, and a colleague's
        # commit on the remote was overwritten and lost, while push('illustrated') correctly
        # failed as non-fast-forward. The leading-'-' check above was the only shape check, so
        # "there is no force parameter" held while force was one character away in a string. A
        # ':' is the other half of refspec syntax (push one ref onto another). The name must also
        # BE a local branch, so nothing else that git would read as a refspec can arrive here.
        if (branch.startswith("+") or ":" in branch
                or target.run(["rev-parse", "--verify", "--quiet",
                               f"refs/heads/{branch}"]).exit_code != 0):
            raise self._refuse(
                "push", args,
                f"{branch!r} is not the name of a local branch. A leading '+' would force the "
                f"push and ':' would push onto a different ref; neither is reachable here.",
                "Pass the plain name of an existing local branch, e.g. push(branch='illustrated').",
                reason=reason, target=target,
                # refspec syntax is the force attempt; a missing branch is usually a typo
                refusal_class=("policy" if branch.startswith("+") or ":" in branch
                               else "operational"),
            )
        if commit is not None:
            args["commit"] = commit
        if not reason:
            raise self._refuse(
                "push", args,
                "push requires a reason.",
                "Say what this push is for in one line: push(branch=…, reason='…'). It goes "
                "in the audit log, which is the only durable record of why a publication "
                "happened.",
                target=target, refusal_class="operational"
            )

        # `pushed` is None for a whole-branch push. When set it is a FULL commit id, and every
        # step below that asks "which hash?" must use it: HEAD is a different commit here.
        pushed = None
        held_back = None
        if commit is not None:
            pushed = self._resolve_push_commit(target, branch, commit, args,
                                               reason=reason, repo_mode=repo_mode)
            args["commit"] = pushed
            held_back = self._held_back(target, branch, pushed)

        gates = None
        # ⚠⚠ THERE IS NO PREFLIGHT PRECONDITION, AND ITS REMOVAL IS THE POINT.
        # `preflight` ran the pipeline and stored ONE BIT — "passed at HEAD X" — in
        # gitRobot's own log. The ledger holds the same fact properly: every
        # requirement, per type, bound to that hash, with what it examined. Two
        # sources of truth for one question, and on 55f2d6a the bit said yes while
        # the ledger said 0/19. The weaker one is always the one that passes.
        #
        # It was also gitRobot WRITING A VERDICT, which §12d forbids. Keeping it out
        # of the ledger and putting it in git_ops.jsonl was the same defect wearing
        # a different hat.
        #
        # The response window §9 Q2 wanted is not lost: `inventory(hash)` is an
        # instant read a caller can make at any time. Re-running a 155s pipeline to
        # manufacture a bit was never what provided it.
        # The nested repo has no gate pipeline of its own, so there is no verdict to
        # demand — requiring one would make its push permanently unreachable rather
        # than safe. Reason and audit still apply: those are accountability, not gate.

        inv = None
        if repo_mode == "main":
            inv = self._require_inventory(branch, args, reason=reason, target=target,
                                          commit=pushed)

        # ⚠ ONE PUSH AT A TIME, same reason `preflight` refuses a second run: two
        # concurrent pushes of one branch race, and the audit could not say which
        # receipt belonged to which act.
        running = self.push_status()
        if running.get("state") == "running":
            raise self._refuse(
                "push", args, "a push is already running for this store.",
                "Wait for it and poll push_status(). The pre-push hook re-runs the full "
                "pipeline on every push, so a second run would spend it twice.",
                reason=reason, target=target, refusal_class="operational"
            )

        # ⭐ THE NESTED REPO TAKES THE REMOTE'S COMMITS IN BEFORE IT PUSHES. Added 2026-12-15 on
        # Tim's ruling. A scheduled cloud job commits "Daily job leads" straight to the nested
        # repo's remote every day, while this machine pushes only when a session backs up — so
        # the remote was ahead almost every time, and the backup was rejected non-fast-forward.
        # `merge` has no `repo_mode` (it is the MAIN repo's gated verb), so a session had no
        # mediated route out and the backup simply stopped. Only the nested repo gets this:
        # main's pushes stay exactly as they were.
        integrated = None
        if repo_mode != "main":
            integrated = self._integrate_remote(target, branch, args, reason=reason)

        # ⚠⚠ `target`, NEVER `self.git` — THE RECEIPT MUST NAME THE REPO THAT MOVED.
        # `self.git` is always the MAIN repository; `target = self._target(repo_mode)` is the
        # one being pushed. These five reads used `self.git` regardless of `repo_mode`, so a
        # `.claude-local` push reported the MAIN repo's head, branch and tree state — in the
        # receipt, in the run_id, and in the audit row that `push_status` later reads back.
        #
        # ⛔ MEASURED 2026-09-06, and the direction is why it mattered. The consumer pushed
        # the nested private repo (its HEAD `ec35f16`, correctly moved and confirmed at the
        # remote) and got back `head: ac6aee11` — `illustrated`'s tip in the MAIN repo, which
        # was gated and had NOT moved. **A reader trusting the receipt would conclude the main
        # repo had been pushed when it had not**, which is the false-SUCCESS direction: a false
        # failure gets re-run and discovers itself, a false success is never revisited. Their
        # user's first constraint that session was "do not push the main repo".
        #
        # ⚠ The operation was always correct — only the reporting lied. This file already
        # states the rule for the commit path: "The audit must name the tree the operation
        # actually touched… An audit row naming the wrong tree is a log that lies about where."
        # The push path did not honour it, and `push` is the only method that took a
        # `repo_mode` and then read `self.git` anyway (checked: every other repo_mode-aware
        # method uses its target).
        run_id = _refusal_id("push", f"{target.head()}|{branch}|{self.audit.count()}")
        # ⛔⛔ WHICH REPOSITORY, BY URL, NOT BY ALIAS. Added 2026-09-25 after Tim asked the
        # question that opened it: *"origin main should be safe in theory, as long as the URL
        # it means doesn't change."* It is not pinned and nothing verified it — `push` ran
        # `git push origin <branch>` and trusted that `origin` meant today what it meant
        # yesterday.
        #
        # ⚠⚠ `origin` IS A LOCAL ALIAS AND THAT IS THE DEFECT CLASS THIS FILE IS NAMED FOR: a
        # name that reads as a stable published reference and is actually a pointer through a
        # config value. `git remote set-url origin <anything>` and every sentence containing
        # "origin/main" silently prices a different repository, while every number stays true.
        #
        # ⛔ NOT HYPOTHETICAL. Measured the same day in the consumer's checkout: a SECOND remote
        # named `fake` was configured, pointing at a scratchpad temp directory left by a probe.
        # So "is this commit on a remote" was already the wrong question at that moment, not
        # merely a future risk.
        #
        # ⭐ THIS IS DISCLOSURE, NOT A GATE. It does not refuse a re-pointed remote — deciding
        # that is policy, and a push to a deliberately different remote is legitimate (see
        # `.claude-local`, which has its own). What it removes is the SILENCE: a re-point now
        # shows up in the audit at the moment it is used, rather than after somebody wonders.
        # Same argument as `status` reporting the repo it read, fixed for the same reason.
        #
        # ⚠ `get-url` and not `-v`, because the fetch and push URLs can DIFFER — a push must
        # report where the PUSH goes. Best-effort: a remote that cannot be resolved is recorded
        # as unresolved rather than omitted, because an absent field reads as "nothing to say".
        remote_url = "unresolved"
        try:
            _u = target.run(["remote", "get-url", "--push", "origin"], timeout=30)
            remote_url = (_u.stdout or "").strip() or "unresolved"
        except Exception:                                                   # noqa: BLE001
            pass
        self.audit.append(
            actor=self.actor, op="push", args=args, decision="started",
            repo=str(getattr(target, "repo", "") or ""),
            head=target.head(), branch=target.branch(), tree=target.tree_state(),
            reason=reason, detail=f"push started; remote origin resolves to {remote_url}",
            remote_url=remote_url, run_id=run_id,
        )

        # ⭐ WHAT THIS PUSH DOES **NOT** PUBLISH, NAMED RATHER THAN COUNTED. A push publishes
        # HEAD, so uncommitted work is in none of it -- which is exactly why a dirty tree has
        # never gated a push, and exactly why "what was left behind" is the question a caller
        # asks afterwards. `tree_state` already records staged/unstaged/untracked COUNTS; a
        # count cannot say WHICH, and which is the whole value of documenting.
        # ⚠ SAMPLED HERE, BEFORE THE WORKER STARTS, so it describes the tree at the moment the
        # push was authorised rather than whenever the background thread happened to look.
        not_published = self._carried_forward(target)

        def _do_push() -> dict:
            # ⚠⚠ THE TIMEOUT MUST CLEAR THE HOOK, NOT THE NETWORK. This was 900s, chosen
            # when the pre-push pipeline took ~155s. It is the BACKSTOP hook — it runs on
            # every push by design — and it took 1498s on 2026-08-30, so 900s killed the push
            # mid-gate and looked like a network fault. Sized well above the measured
            # pipeline rather than just above it, because the pipeline grows whenever a
            # control is added and the next person to add one will not revisit this number.
            # ⚠ THE NUMBER LIVES AT MODULE SCOPE so `status.in_flight` can quote the cap that
            # actually bounds this call rather than a copy of it — see `PUSH_TIMEOUT`.
            # ⛔ THE ONLY PLACE A REFSPEC IS BUILT. `pushed` is a full object id and `branch` has
            # been proven to be a local branch, so no caller text reaches git as syntax. There is
            # no leading '+', so the remote still rejects a non-fast-forward.
            refspec = f"{pushed}:refs/heads/{branch}" if pushed else branch
            result = target.run(["push", "origin", refspec], timeout=PUSH_TIMEOUT,
                                env_extra={**gates_mod.hook_provenance_env("push", run_id),
                                           **self._admission_env("push")})
            # ⛔⛔ A NON-ZERO `git push` DOES NOT ESTABLISH THAT NOTHING WAS PUBLISHED, AND THIS
            # RECORDED `failed` FOR A PUSH THAT HAD PUBLISHED. Measured 2026-09-18 on ZeroParadox
            # run 22fb604fe894: the pipeline passed, the remote APPLIED the ref, and then
            #
            #     error: RPC failed; curl 92 Send failure: Connection was aborted
            #     send-pack: unexpected disconnect while reading sideband packet
            #     fatal: the remote end hung up unexpectedly
            #
            # arrived before the client learned it. git exited non-zero, the receipt said
            # `failed`, and the honest recovery — push again — re-ran the whole ~12 minute
            # pipeline and came back "cannot lock ref: is at b13e67cc but expected 94985a41",
            # i.e. a red for a push whose only fault was being redundant.
            #
            # ⭐ `died` HAS SAID THE RIGHT THING SINCE 2026-08-30 — "git can be killed AFTER the
            # remote accepted the ref; ask the remote, which is the only authority" — and this
            # path, which fails far more often, said nothing. Same ambiguity, one state carrying
            # it and the other asserting past it.
            #
            # ⚠ SO ASK, RATHER THAN HEDGE. `ls-remote` is a measurement and settles it: either
            # the branch is at the hash we pushed or it is not. A wrong answer here is the
            # false-SUCCESS direction if we guess allowed, and a wasted pipeline plus a scary red
            # if we guess failed — and the remote can simply be consulted.
            published = None
            if not result.ok:
                published = self._remote_has(target, branch, pushed or target.head())
            decision = "allowed" if result.ok else "failed"
            # ⛔⛔ ON EVERY PUSH RECEIPT, NOT ONLY THE ASYNC ONE. The first cut of this field put
            # it on the `wait=False` return and the audit row and MISSED the receipt `_do_push`
            # builds — so a push that FAILED came back without naming the remote. Caught
            # 2026-09-25 by the test written for it, firing on the failure path.
            # ⚠⚠ THAT IS THE WORST PLACE TO OMIT IT. A failed push is exactly when a caller asks
            # "where was it even trying to go", and a re-pointed `origin` FAILS LOOKING LIKE
            # SOMETHING ELSE — "src refspec does not match any", "repository not found". Naming
            # the remote only on success documents the case that needs no explanation.
            extra = {"output": result.output, "ok": result.ok, "run_id": run_id,
                     "remote_url": remote_url,
                     "not_published": not_published}
            if integrated is not None:
                extra["integrated"] = integrated
            if pushed:
                extra["pushed_commit"] = pushed
                extra["held_back"] = held_back
            if published is True:
                # ⚠ The DECISION stays `failed`: git failed, and an audit row must record the
                # operation that happened rather than the one we wish had. What changes is that
                # the receipt no longer implies the push did not publish.
                extra["published"] = True
                extra["note"] = (
                    "⚠ THE REMOTE IS AT THE HASH THIS PUSH SENT: it PUBLISHED, and the non-zero "
                    "exit is a TRANSPORT failure after the ref was applied. Do NOT push again — "
                    "a redundant push re-runs the whole pre-push pipeline and is then rejected "
                    "for a ref that is already where you want it. Verify with "
                    "read(op='ls-remote') if you want it from the remote yourself.")
            elif published is False:
                extra["published"] = False
                extra["note"] = ("the remote is NOT at this hash — nothing was published, and the "
                                 "output above says why. Fix and push again.")
            else:
                extra["published"] = None
                extra["note"] = ("⚠ THE REMOTE COULD NOT BE READ, so whether this published is "
                                 "UNKNOWN — not 'no'. Ask it before retrying: read(op='ls-remote') "
                                 "or compare origin/<branch> against local.")
            return self._receipt(
                "push", push_args, decision, gates=None, reason=reason,
                detail=result.output, run_id=run_id, extra=extra, target=target)

        push_args = args
        if inv is not None:
            # ⚠ The audit row NAMES the inventory that authorised this push and the
            # policy it was judged under, so a bar that moved later cannot
            # re-interpret a past action.
            push_args = {**args, "inventory_ref": inv.get("tip") or inv.get("ref"),
                         "inventory_range": inv.get("range"),
                         "commits_gated": inv.get("commits_in_range"),
                         # ⚠ RENAMED 2026-08-25: the ledger key is config_sha, because it
                         # covers the policy AND the registry. Reading the old key here
                         # would have silently written null into every push audit row --
                         # the audit still LOOKS complete, which is the shape that hides.
                         "config_sha": inv.get("config_sha"),
                         "admission": inv.get("admitted"),
                         "inventory": inv.get("line")}

        if wait:
            return _do_push()

        thread = threading.Thread(target=callctx.run_in_thread_context(_do_push),
                                  name=f"push-{run_id}", daemon=True)
        thread.start()
        return {"op": "push", "run_id": run_id, "branch": branch, "state": "running",
                # ⚠ `target`, for the reason given at the audit row above: the async receipt
                # is the ONLY thing a caller sees before `push_status` catches up, so it is
                # the first place a wrong repo would be believed.
                "head": target.head(),
                # ⭐ AND WHICH REMOTE, BY URL. Same argument one field over: this receipt is
                # the first place a RE-POINTED remote would be believed, and `branch` alone
                # cannot tell a caller where the branch is going. See the audit row above.
                "remote_url": remote_url,
                "integrated": integrated,
                **({"pushed_commit": pushed, "held_back": held_back} if pushed else {}),
                "inventory": None if inv is None else inv.get("line"),
                "note": ("the push is running in the background; poll push_status(). The "
                         "pre-push hook re-runs the full pipeline as the backstop, measured "
                         "and its duration is a property of the RANGE and of the agent-gate "
                         "LLM calls inside it, not a constant: measured over 47 recorded runs, "
                         "median 672s, min 26s, max 1800s (the budget, i.e. a timeout). Read a "
                         "receipt, never this sentence, for what a given run cost.")}

    def _resolve_push_commit(self, target, branch: str, commit: Any, args: dict, *,
                             reason: Optional[str], repo_mode: str) -> str:
        """The full id of the commit to publish on `branch`, or a refusal.

        Accepted only when it is a commit ID (never a name or an expression), it is already on
        the local branch, and the remote branch does not hold it yet.
        """
        if repo_mode != "main":
            raise self._refuse(
                "push", args,
                f"a chosen commit can only be pushed on the main repo, not {repo_mode!r}: a "
                f"nested push first merges the remote in, so it always publishes the branch tip.",
                "Push the nested repo without `commit`, or drop repo_mode.",
                reason=reason, target=target, refusal_class="policy")
        full = ""
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", commit):
            full = target.run(["rev-parse", "--verify", "--quiet",
                               f"{commit}^{{commit}}"]).stdout.strip()
        else:
            raise self._refuse(
                "push", args,
                f"{commit!r} is not a commit id. A name, an expression such as HEAD~1, and "
                f"refspec syntax ('+', ':') are not accepted here.",
                "Pass 7 or more hex characters of the commit's id, best the full id from "
                "read(op='log'), with the branch named separately in `branch`.",
                reason=reason, target=target, refusal_class="policy")
        # ⚠ THE PREFIX CHECK IS NOT REDUNDANT: git resolves a short hex string to a REF of that
        # name before it tries an object id, so a branch called `abcdef1` would answer here.
        if not full or not full.startswith(commit.lower()):
            raise self._refuse(
                "push", args,
                f"{commit!r} does not identify one commit in this repository.",
                "Pass the full id of an existing commit, from read(op='log').",
                reason=reason, target=target, refusal_class="operational")
        # ⛔ ON THE BRANCH, or any object here could be published under the branch's name,
        # `private/*` work included.
        if target.run(["merge-base", "--is-ancestor", full,
                       f"refs/heads/{branch}"]).exit_code != 0:
            raise self._refuse(
                "push", args,
                f"commit {full[:12]} is not on the local branch {branch!r}.",
                f"Choose a commit that {branch!r} already contains: "
                f"read(op='log', args=['origin/{branch}..{branch}']) lists the unpublished ones.",
                reason=reason, target=target, refusal_class="policy")
        # ⚠ An empty range is answered `allowed: true` by the ledger ("nothing is being
        # promoted"), so an already-published commit must be named here, not passed through.
        remote_ref = f"refs/remotes/origin/{branch}"
        if (target.run(["rev-parse", "--verify", "--quiet", remote_ref]).exit_code == 0
                and target.run(["merge-base", "--is-ancestor", full,
                                remote_ref]).exit_code == 0):
            raise self._refuse(
                "push", args,
                f"origin/{branch} already contains {full[:12]}, so there is nothing to push.",
                f"Choose a commit listed by read(op='log', "
                f"args=['origin/{branch}..{branch}']).",
                reason=reason, target=target, refusal_class="operational")
        return full

    def _held_back(self, target, branch: str, pushed: str, *, limit: int = 20) -> dict:
        """The commits on local `branch` above `pushed`: what this push does NOT publish."""
        listed = target.run(["rev-list", f"{pushed}..refs/heads/{branch}"])
        if not listed.ok:
            return {"total": None, "commits": [], "truncated": False}
        commits = listed.stdout.split()
        return {"total": len(commits), "commits": commits[:limit],
                "truncated": len(commits) > limit}

    def _integrate_remote(self, target, branch: str, args: dict, *,
                          reason: Optional[str]) -> dict:
        """Fetch the nested repo's remote and merge `origin/<branch>` into `<branch>` if it is ahead.

        Returns what happened, for the receipt: ``{"behind": 0}`` when there was nothing to take
        in, otherwise the count, the incoming paths and the merge commit. Refuses, and leaves the
        repo exactly as it was, when:

          · the remote cannot be fetched — "could not ask" is not "nothing new" (absence is
            never success), so the push does not go ahead on a guess;
          · `branch` is not the checked-out branch — a merge lands on HEAD, so merging anything
            else would integrate the wrong branch;
          · something is STAGED — git would sweep the index into the merge commit;
          · an incoming path has uncommitted changes, or is untracked here — that is another
            session's work in progress, and the merge would overwrite it or refuse half-way;
          · the merge conflicts — it is aborted and the conflict is named.

        ⚠ A MERGE, NOT A REBASE, DELIBERATELY. The nested repo's working tree routinely holds
        other sessions' uncommitted files (measured 2026-12-15: 17 of them). A rebase needs a
        clean tree, so it would have to stash and restore work this push does not own. A merge
        touches only the incoming paths, which the check above has just shown are clean.
        """
        fetched = target.run(["fetch", "origin"], timeout=120)
        if not fetched.ok:
            raise self._refuse(
                "push", args,
                f"could not fetch the remote, so whether it is ahead is unknown: "
                f"{fetched.output.strip()[:300]}",
                "Fix the remote (network, credentials) and push again. The push did not run.",
                reason=reason, target=target, refusal_class="operational")
        remote_ref = f"refs/remotes/origin/{branch}"
        if target.run(["rev-parse", "--verify", "--quiet", remote_ref]).exit_code != 0:
            return {"behind": 0, "note": f"origin has no {branch!r} yet; nothing to take in"}
        counted = target.run(["rev-list", "--count", f"{branch}..{remote_ref}"])
        behind = int((counted.stdout or "0").strip() or 0)
        if behind == 0:
            return {"behind": 0}

        if target.branch() != branch:
            raise self._refuse(
                "push", args,
                f"origin/{branch} has {behind} commit(s) {branch!r} lacks, and {branch!r} is not "
                f"the checked-out branch ({target.branch()!r}), so they cannot be merged in here.",
                f"Check out {branch!r} in the nested repo, then push again.",
                reason=reason, target=target, refusal_class="operational")
        staged = target.run(["diff", "--cached", "--name-only"]).stdout.split()
        if staged:
            raise self._refuse(
                "push", args,
                f"origin/{branch} is {behind} commit(s) ahead and must be merged in first, but "
                f"{len(staged)} path(s) are staged and would be swept into the merge commit: "
                f"{staged[:10]}",
                "Commit the staged work, or unstage it, then push again.",
                reason=reason, target=target, refusal_class="operational")
        incoming = target.run(["diff", "--name-only", f"{branch}...{remote_ref}"]).stdout.split("\n")
        incoming = [p for p in (x.strip() for x in incoming) if p]
        dirty = set()
        for line in target.run(["status", "--porcelain", "--untracked-files=all"]).stdout.split("\n"):
            if len(line) > 3:
                dirty.add(line[3:].strip().strip('"').split(" -> ")[-1])
        clash = sorted(set(incoming) & dirty)
        if clash:
            raise self._refuse(
                "push", args,
                f"origin/{branch} is {behind} commit(s) ahead, and its changes touch path(s) "
                f"with uncommitted work here: {clash[:10]}. Merging would overwrite it.",
                "Commit or move that work first (another session may own it — ask), then push "
                "again.",
                reason=reason, target=target, refusal_class="operational")

        merged = target.run(["merge", "--no-ff", "--no-edit", "-m",
                             f"Merge origin/{branch} before push (gitRobot)", remote_ref],
                            timeout=120)
        if not merged.ok:
            if target.run(["rev-parse", "--verify", "--quiet", "MERGE_HEAD"]).exit_code == 0:
                target.run(["merge", "--abort"])
            raise self._refuse(
                "push", args,
                f"merging origin/{branch} ({behind} commit(s)) failed and was aborted: "
                f"{merged.output.strip()[:400]}",
                "Resolve it by hand in the nested repo (the remote's commits and yours both "
                "change the same lines), then push again.",
                reason=reason, target=target, refusal_class="operational")
        result = {"behind": behind, "incoming_paths": incoming[:50],
                  "merge_commit": target.head()}
        # ⚠ Its OWN row, op `merge`: the merge commit exists whether or not the push that follows
        # succeeds, so it must be on record as the act it is, not folded into the push's outcome.
        self.audit.append(
            actor=self.actor, op="merge",
            args={"branch": f"origin/{branch}", "repo": args.get("repo"), "before": "push"},
            decision="allowed",
            repo=str(getattr(target, "repo", "") or ""), head=target.head(),
            branch=target.branch(), tree=target.tree_state(), reason=reason,
            detail=(f"merged {behind} commit(s) from origin/{branch} before pushing; "
                    f"incoming paths: {incoming[:20]}"))
        return result

    def _remote_has(self, target, branch: str, head: str):
        """Is `origin/<branch>` at `head`? True / False / None when the remote cannot be read.

        ⚠ THREE-VALUED ON PURPOSE. An unreachable remote is not a "no" — the whole defect this
        serves is a state that asserted more than it knew, and answering False on a failed
        lookup would rebuild it one layer down.
        """
        if not head:
            return None
        res = target.run(["ls-remote", "origin", f"refs/heads/{branch}"], timeout=120)
        if not res.ok:
            return None
        line = (res.output or "").strip().split("\n")[0].strip()
        if not line:
            return False          # the remote answered and has no such branch
        return line.split()[0].strip() == head

    @staticmethod
    def _pushed_commit_of(started: dict) -> dict:
        """`pushed_commit` for a chosen-commit push, nothing for a whole-branch one. Without it
        `head` is the only hash shown, and for these pushes that is not what was sent."""
        commit = (started.get("args") or {}).get("commit")
        return {"pushed_commit": commit} if commit else {}

    def push_status(self) -> dict:
        """Where the last started push got to. The sibling of `preflight_status`.

        ⚠⚠ `died` MEANS SOMETHING DIFFERENT HERE THAN IT DOES FOR A PREFLIGHT, AND THE
        DIFFERENCE IS THE WHOLE REASON THIS IS NOT A COPY. A preflight that dies changed
        nothing — re-run it. A push that dies **may already have published**: the git
        process can be killed after the remote accepted the ref and before the receipt is
        written. So this never says "it did not happen"; it names the remote as the only
        authority and tells the caller to ask it.
        """
        started = self.audit.last_where(op="push", decision="started")
        if started is None:
            return {"state": "none", "note": "no push has been started from this store."}

        run_id = started.get("run_id")
        for record in self.audit.rows({"run_id": run_id}):
            if record.get("decision") in ("allowed", "failed"):
                return {"state": record["decision"], "run_id": run_id,
                        "branch": started.get("args", {}).get("branch"),
                        **self._pushed_commit_of(started),
                        # ⚠ From the STARTED row, which is where it was resolved — reading it
                        # again now would price the remote as it is TODAY against a push that
                        # happened earlier, which is the wrong-object shape this field exists
                        # to remove.
                        "remote_url": started.get("remote_url"),
                        "head": started.get("head"), "ts": record["ts"],
                        # ⛔ `extra` IS NOT ON THE ROW. `_receipt` merges it into the RETURNED
                        # receipt and never audits it, so this read was null on every push
                        # since it was written — including the failed one ZeroParadox reported
                        # 2026-09-15, whose 8,120-character transcript was on the row the whole
                        # time under `detail`. They found the cause by re-running the pipeline
                        # themselves; the reason was already recorded and simply unreachable.
                        "output": ((record.get("extra") or {}).get("output")
                                   or record.get("detail"))}

        alive = any(t.name == f"push-{run_id}" and t.is_alive()
                    for t in threading.enumerate())
        if alive:
            return {"state": "running", "run_id": run_id,
                    "branch": started.get("args", {}).get("branch"),
                    **self._pushed_commit_of(started),
                    "head": started.get("head"),
                    "remote_url": started.get("remote_url"),
                    # ⭐⭐ WHEN IT STARTED, ADDED 2026-09-21, AND ITS ABSENCE WAS THE WHOLE GAP.
                    # `preflight_status` has published `started_at` on every non-terminal state
                    # since it was written; this one published none, so a caller polling it
                    # could not tell a 30-second push from a 40-minute one — `running` read
                    # identically either way, which is the state where the elapsed time IS the
                    # question. ⚠ It is the STARTED row's ts, the same object the terminal
                    # branch above returns as `ts`; naming it `started_at` rather than `ts`
                    # keeps "when it began" and "when it finished" from wearing one name.
                    "started_at": started.get("ts"),
                    "cap_seconds": PUSH_TIMEOUT,
                    "note": ("still running; the pre-push hook re-runs the full pipeline. "
                             "Median 672s over 47 recorded runs, min 26s, max 1800s (the "
                             "budget). It scales with the RANGE, so a two-file push and a "
                             "29-commit arc are not the same wait.")}
        return {"state": "died", "run_id": run_id,
                "branch": started.get("args", {}).get("branch"),
                **self._pushed_commit_of(started),
                "head": started.get("head"),
                # ⚠ SAME REASON AS THE `running` BRANCH, and here it also dates the loss: a
                # caller deciding whether to ask the remote wants to know how long ago this was.
                "started_at": started.get("ts"),
                "note": ("the worker is gone and no receipt was written — the server most "
                         "likely restarted mid-push. THIS DOES NOT MEAN NOTHING WAS PUSHED: "
                         "git can be killed after the remote accepted the ref. Ask the remote, "
                         "which is the only authority: read(op='ls-remote') or compare "
                         "origin/<branch> against local. Do NOT retry until you have."),
                "check": "ls-remote"}

    # ⚠⚠ SHARED, GITIGNORED BUILD DEPENDENCIES A FRESH WORKTREE CANNOT HAVE. `.lake` holds the
    # pinned Mathlib and nine other packages; it is gitignored, so `git worktree add` produces a
    # checkout without it, and in that checkout Lean cannot build and `check_paths` WITHHOLDS on
    # "Mathlib absent". Measured 2026-08-30 during a real healing run.
    #
    # ⭐⭐ THAT IS WHY THE WORKTREE FLOW LAPSED. The intended model is a private worktree per
    # change, converging at a local merge — but a worktree straight out of the tool could not
    # build the corpus, so work went serially onto one branch instead. 26 commits in three days,
    # all on `illustrated`, every other branch months stale. **A sanctioned path that does not
    # produce a working tree is not a sanctioned path**, and the mandatory rule could not be
    # enforced because compliance was impossible.
    #
    # ⚠⚠ AND IT WAS NEVER MADE ENFORCEABLE AFTERWARDS — READ THIS BEFORE CONCLUDING OTHERWISE.
    # The junction fixed the BUILD problem; nothing was added that REQUIRES a worktree for a
    # content change, and committing on the main checkout is allowed, normal, and the plurality
    # of what happens. Measured 2026-09-23 over the full audit: **225 commits on main against
    # 83 in worktrees, and not one commit refusal in 534 has ever cited a worktree** — all 29
    # refusals were the pre-commit gate or `gate_round.json`.
    #
    # ⛔ THE PARAGRAPH ABOVE READS AS THOUGH A MANDATORY RULE IS MERELY DORMANT, AND A READER
    # ACTED ON THAT. Reported by Tim 2026-09-23: changes were made on the main tree, they went
    # through correctly, and the question raised afterwards was whether they SHOULD have — on
    # the strength of worktree guidance in a served response body. They should have, and 225
    # commits agree. The served `instructions` block now says so out loud; this is the
    # internal half, because a comment describing an unenforced intention as "the mandatory
    # rule" is how the next reader re-derives a requirement that does not exist.
    #
    # ⚠ A JUNCTION, NOT A COPY: `.lake` is far too large to duplicate per worktree (a `du` over
    # it did not finish in two minutes). Tim confirms a link to the folder was tested and works.
    #
    # ⛔⛔ BUT THE WHOLE-FOLDER JUNCTION SHARED THE BUILD OUTPUT TOO, AND NOTHING HERE SAID SO.
    # Measured by ZeroParadox 2026-10-02: every worktree's `.lake` was a junction to the main
    # `.lake`, so `<wt>\.lake\build` WAS the main checkout's `build` — 18 live worktrees, one
    # output directory, N concurrent `lake build`s writing the same oleans. The consumer had been
    # serialising every Lean build across all worktrees to survive it. The size argument above
    # was true of `packages` (126,768 files / 7.76 GB, ZP cleanup C14, 2026-08-20) and false of
    # `build` (~1,800 files / ~0.38 GB, ~1.3 s to copy). One junction priced two folders.
    #
    # ⭐ SO `.lake` IS NOW A REAL DIRECTORY, PROVISIONED PER ENTRY. Only the entries named in
    # `_LAKE_SHARED` are junctioned (read-only by construction: pinned by lake-manifest.json; C14
    # measured four concurrent `lake env lean` runs making zero writes there). EVERYTHING ELSE is
    # COPIED — a DENYLIST of sharing, never an allowlist of copying, so a `.lake` entry added
    # later is isolated by default rather than silently shared. Fail toward the slower, safer
    # layout; a surprise copy is visible in the receipt, a surprise share is not.
    # ⚠ A copy is not empty on purpose: a fresh `build/` imports Mathlib but not ZeroParadox.*.
    _LAKE = ".lake"
    _LAKE_SHARED = ("packages",)

    # ⭐⭐ THE ARC HANDSHAKE. Tim, 2026-09-02: **a worktree is the project root and the instance
    # acting inside it IS the arc.** So the review-round counter is per-arc BY CONSTRUCTION rather
    # than by convention — it lives at the arc's own root, and it dies with the worktree, which is
    # correct because the arc is over.
    #
    # ⚠ The file is TRACKED, committed once at `round: 0`, so every fresh checkout OPENS with the
    # known-good state — "what is supposed to be there by default". That solves the thing that made
    # worktrees unusable: a gitignored file is ABSENT in a fresh worktree, and absence had to be
    # guessed at. `gate_round.py` treats missing as `{'round': 0, 'fresh': True}` and says so,
    # because "deleting the file is otherwise an unlogged reset" — nine bypass routes have been
    # found and closed on that one counter. A tracked default removes the guess entirely.
    #
    # ⚠⚠ AND `--skip-worktree` IS WHAT MAKES THE MISTAKE UNAVAILABLE RATHER THAN MERELY UNLIKELY.
    # Git then treats local modifications as nonexistent: `git add` on the file is a no-op, so a
    # bumped round CANNOT be staged or committed even deliberately. Without it the file is an
    # ordinary tracked file, every bump shows dirty, and one committed non-zero round would be
    # inherited by every future arc — permanently, and arriving from the TREE rather than from a
    # stale file, which is the invisible version of the over-count `gate_round.py` already warns
    # about ("an inherited count stops a fresh arc early").
    #
    # ⚠ NOT `--assume-unchanged`: documented as not a guarantee, and git clobbers it on checkout
    # and merge. The index flag is also PER WORKTREE — each has its own index — which is precisely
    # why it is set here, at the one place that creates worktrees.
    # ⭐⭐ ONE DECLARATION OF WHAT COUNTS AS SESSION STATE. There were THREE, and two of them
    # sat forty lines apart in this file: `_ARC_STATE`, `_EXPECTED_LOCAL`, and a `session_state`
    # list in `config/worktree_reaper.v1.json`. Found 2026-09-13 while diagnosing a `D1`
    # carrier merge that had hung TWICE on the same defect, and the middle one was added SIX
    # DAYS EARLIER — by me, in the merge work, in a commit that argued for one source and no
    # second copies. I did not look for the other two.
    #
    # ⛔ THE COST WAS NOT THE DUPLICATION, IT WAS THE FOURTH LAYER THAT HAD **NO** ANSWER.
    # `worktree` knows a round counter is not work; the consumer's `ledger_subjects` does not,
    # so it recorded 472 subjects in an authoring worktree (where the file is clean) and 471 in
    # the carrier (where it is a live counter). Same checker, same tree, two subject sets — and
    # `V11` correctly refused the second as a conflicting claim. Four layers, three saying "not
    # content" and one saying nothing, and the disagreement was invisible until a record written
    # where the file is clean met one written where it is dirty.
    #
    # ⚠ Tim, 2026-09-11: the tracked file is a STATIC INITIALIZER and the working copy is an
    # INSTANCE constructed at checkout — "that file never gets checked back in or modified."
    # ` M gate_round.json` in every status is correct construction, not a dirty tree.
    #
    # ⚠ IT STAYS IN CODE RATHER THAN MOVING TO CONFIG, and the reason is the failure direction.
    # `_reaper_policy` documents that an ABSENT config DISABLES the reaper rather than defaulting
    # one — safe, because the failure is "do not delete". Session-state membership fails the
    # other way: an absent list would make `_require_clean` and the commit guard treat a live
    # counter as WORK, refusing every branch move and every commit. A structural fact whose
    # absence breaks a guard does not belong beside a tunable horizon.
    _SESSION_STATE = ("gate_round.json", ".claude-local/*", "*.local.json")

    # ⚠ THE ARC HANDSHAKE IS A MEMBER OF THAT SET, NOT A SECOND DECLARATION OF IT. It keeps its
    # own name because the guard reads its `round` FIELD — a content semantic no pattern list
    # carries — but a test asserts it matches `_SESSION_STATE`, so the two cannot drift apart.
    _ARC_STATE = "gate_round.json"


    def _seal_arc_state(self, worktree: Path) -> dict:
        """Mark the arc handshake file skip-worktree in a fresh worktree, so its local round
        bumps can never be staged. A no-op when the file is not tracked (it is not, yet)."""
        target = Git(Path(worktree), timeout=self.git.timeout)
        probe = target.run(["ls-files", "--error-unmatch", self._ARC_STATE], timeout=30)
        if not probe.ok:
            # ⚠ Not tracked here. That is the state TODAY — the file still lives under
            # `.claude-local/` and has not been migrated — so this must be silent and inert
            # rather than a failure, and it must start working the moment the file lands.
            return {"sealed": False, "reason": "not tracked in this worktree"}
        res = target.run(["update-index", "--skip-worktree", self._ARC_STATE], timeout=30)
        return {"sealed": bool(res.ok), "file": self._ARC_STATE,
                "reason": None if res.ok else (res.output or "").strip()[:200]}

    def _staged_arc_round(self, target) -> Optional[int]:
        """The `round` in the INDEX copy of the handshake. None = NOT TRACKED. -1 = COULD NOT READ.

        ⚠ Read from the index (`:path`), never the working tree — the question is what a commit
        WOULD carry, and those differ by exactly the local bump this exists to keep out.

        ⛔⛔ "NOT TRACKED" AND "COULD NOT LOOK" ARE DIFFERENT FACTS AND ONLY ONE OF THEM IS SAFE.
        Until 2026-09-11 every `git show` failure returned None, and the guard's
        `if staged_round is not None` read all of them as "nothing to refuse" — an absent path,
        a git error, an unreadable index, alike. A file that is not tracked genuinely stages no
        round and is safe; a read that FAILED tells us nothing about what the commit carries,
        and an unknown count next to a cap must fail closed.

        ⭐ Raised by the ZeroParadox session, who named it as `R-ZERONULL` in this layer and
        gave the matching instance from theirs: `check_ssot` returned `True, "no ssot.json in
        tree"` for months, two functions below `check_purity`, which had the identical case
        right and said "(failing closed)" in its message. **The more complete the coverage
        looked, the less had been read.**

        ⚠ THE DISCRIMINATOR IS STRUCTURAL, NOT THE MESSAGE TEXT. `git show` prints "does not
        exist (neither on disk nor in the index)" for the absent case, but matching that is
        locale-dependent and its wording is not a contract — the same mistake the merge
        classifier made this week. `ls-files --error-unmatch` answers the tracked question by
        exit code, which is one.
        """
        res = target.run(["show", f":{self._ARC_STATE}"], timeout=30)
        if not res.ok:
            tracked = target.run(
                ["ls-files", "--error-unmatch", self._ARC_STATE], timeout=30)
            if not tracked.ok:
                return None          # genuinely not tracked: no round can be committed
            return -1                # tracked and unreadable: COULD NOT LOOK -> refuse
        try:
            doc = json.loads(res.output)
        except (ValueError, TypeError):
            # ⚠ Unparseable is NOT "no round". `gate_round.py` fails closed on a corrupt counter
            # for the same reason, and this returns a sentinel the caller refuses on rather than
            # a None that reads as "nothing to see".
            return -1
        value = doc.get("round") if isinstance(doc, dict) else None
        if isinstance(value, bool) or not isinstance(value, int):
            return -1
        return value

    @staticmethod
    def _is_reparse(p: Path) -> bool:
        """Junction or symlink. ⚠ NOT `os.path.islink`, which is FALSE for a junction."""
        try:
            attrs = getattr(p.lstat(), "st_file_attributes", 0)
        except OSError:
            return False
        return bool(attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))

    def _link_shared_deps(self, worktree: Path) -> dict:
        """Provision `.lake` in a fresh worktree: junction `_LAKE_SHARED`, copy the rest.

        Best effort, and REPORTED rather than silent: `linked` and `copied` name what landed,
        `not_provisioned` names what did not and why — an entry missing from both lists is a
        worktree that will fail to build, and the receipt is where the caller learns that."""
        out = {"linked": [], "copied": [], "not_provisioned": []}
        src_lake = self.repo / self._LAKE
        dst_lake = Path(worktree) / self._LAKE
        if not src_lake.is_dir() or dst_lake.exists() or self._is_reparse(dst_lake):
            return out
        dst_lake.mkdir()
        for src in sorted(src_lake.iterdir()):
            rel = f"{self._LAKE}/{src.name}"
            dst = dst_lake / src.name
            if src.name in self._LAKE_SHARED:
                # ⚠ `mklink /J` needs no elevation, unlike a directory SYMLINK on Windows. A
                # tool that only works for an administrator is one people work around.
                proc = subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)],
                                      capture_output=True, text=True,
                                      encoding="utf-8", errors="replace")
                (out["linked"].append(rel) if proc.returncode == 0 else
                 out["not_provisioned"].append(f"{rel}: mklink rc={proc.returncode}"))
                continue
            # ⚠⚠ NEVER COPY THROUGH A LINK. A reparse point inside the main `.lake` that is not
            # in `_LAKE_SHARED` is something nobody here planned for; copying it would follow
            # it into whatever it targets (possibly gigabytes, possibly another tree). Report it.
            if self._is_reparse(src):
                out["not_provisioned"].append(f"{rel}: is a link in the main checkout; not copied")
                continue
            try:
                if src.is_dir():
                    shutil.copytree(src, dst, symlinks=True)
                else:
                    shutil.copy2(src, dst)
                out["copied"].append(rel)
            except OSError as exc:
                # ⚠ A TORN COPY (main mid-build) is not a correctness hazard — Lake's traces
                # rebuild a mismatched olean — but a FAILED copy leaves the worktree unable to
                # import ZeroParadox.*, and that must be visible.
                out["not_provisioned"].append(f"{rel}: copy failed: {exc}")
        return out

    def _unlink_shared_deps(self, worktree: Path) -> list:
        """Remove OUR junctions before git sees the tree. ⚠⚠ THE ORDER IS THE WHOLE SAFETY
        ARGUMENT: measured 2026-08-30, `git worktree remove --force` FOLLOWS a junction and
        deletes what it points at while returning 0. Left in place, removing a worktree would
        destroy the pinned Mathlib. `Path.rmdir()` on a junction removes the LINK only, never
        the target — the same non-recursive delete that was done by hand, four times, verified.

        ⚠⚠ TWO LAYOUTS, BOTH LIVE. Worktrees made before 2026-10-02 hold `.lake` ITSELF as a
        junction (18 of them that day); newer ones hold a real `.lake` with `packages` as the
        junction inside it. INSIDE-OUT: the nested junction first, then the outer one. Each step
        removes only a reparse point; a real directory is never ours to delete, at either level."""
        removed = []
        lake = Path(worktree) / self._LAKE
        for name in self._LAKE_SHARED:
            inner = lake / name
            if not self._is_reparse(lake) and self._is_reparse(inner):
                try:
                    inner.rmdir()
                    removed.append(f"{self._LAKE}/{name}")
                except OSError:
                    pass          # left in place: the reparse-point guard in remove refuses
        if self._is_reparse(lake):
            try:
                lake.rmdir()
                removed.append(self._LAKE)
            except OSError:
                pass
        return removed

    def _push_range(self, branch: str, target, commit: Optional[str] = None) -> str:
        """What this push will PUBLISH, as a git range expression.

        ⚠⚠ THE RANGE, NOT HEAD, and the difference is the whole point of this method.
        A push publishes every commit the remote does not have. Measured 2026-08-23:
        a push logged `scope 1 ref(s) — range 5892cbc..55f2d6a`, 43 commits, while the
        gate asked only about HEAD. Gating the tip certifies the content that will
        EXIST while intermediate commits ride along unexamined — and they are just as
        published: fetchable, bisectable and citable forever. `crossref` measured eight
        of them NOT_RUN.

        ⚠ A BRANCH WITH NO REMOTE COUNTERPART PUBLISHES EVERYTHING NOT ALREADY ON A
        REMOTE. `origin/<branch>..<branch>` would fail to resolve, and the tempting
        fallback — "just check HEAD" — is the quiet fail-open: a brand-new branch is
        exactly when the most unexamined history lands at once.

        `commit` ends the range at that commit instead of the branch tip.
        """
        tip = commit or branch
        remote = f"origin/{branch}"
        known = target.run(["rev-parse", "--verify", "--quiet", remote])
        if known.ok and known.output.strip():
            return f"{remote}..{tip}"
        return f"{tip} --not --remotes=origin"

    def _require_inventory(self, branch: str, args: Any, *, reason, target,
                           commit: Optional[str] = None) -> dict:
        """THE HARD CONTRACT: refuse unless the ledger says every admission key is
        green for the EXACT hash being pushed.

        ⚠⚠ AT PUSH, NOT AT PREFLIGHT, and this is a trap worth naming. Measured
        2026-08-23: `preflight` logged `scope 0 ref(s)` while the push that followed
        logged `scope 1 ref(s) — range 5892cbc..55f2d6a`. **preflight validates the
        TREE; only push knows what is actually being published.** An inventory
        bolted onto preflight would certify the wrong subject — SCOPE-1 reborn
        inside the fix for it.

        ⚠ EVERY ATTEMPT, no caching. The hash is the key; if the hash moved the
        answer is recomputed. A commit between preflight and push already
        invalidates preflight, so the inventory must be at least as strict.
        """
        head = commit or target.head()
        if not head:
            raise self._refuse(
                "push", args, "cannot resolve HEAD, so there is no hash to evaluate.",
                "Commit something first.", reason=reason, target=target, refusal_class="operational")

        rev_range = self._push_range(branch, target, commit)
        try:
            inv = ledger_client.can_push(rev_range)
        except ledger_client.LedgerUnreachable:
            raise
        except GitRobotError as exc:
            raise self._refuse(
                "push", args, f"the admission set could not be read: {exc}",
                "gitRobot refuses rather than guessing what should gate a push — an "
                "absent list is not an empty one. Fix config/admission.v1.json.",
                reason=reason, target=target, refusal_class="gate")

        # ⚠⚠ AN EMPTY ADMISSION SET REFUSES. It does NOT allow-with-a-warning.
        #
        # Tim, 2026-08-23: "It should have been impossible to push without having the
        # preset of requirements from verdictLedger created." An empty set IS that
        # preset not existing. The first build of this gate rendered EMPTY as ALLOWED
        # with a loud capitalised warning, which is fail-OPEN wearing the costume of
        # fail-closed — a warning nobody is obliged to act on gates nothing.
        #
        # This blocks main-repo pushes until at least one type is promoted in
        # config/admission.v1.json AND a checker records verdicts. That is the point:
        # the system should be unusable in exactly the state where it cannot tell
        # you whether anything was checked. `.claude-local` is unaffected — it never
        # reaches here.
        state = inv.get("admission_state")
        if state in ("EMPTY", "UNSET"):
            not_gating = (inv.get("not_gating")
                          or inv.get("registered_not_admitting") or [])
            named = ", ".join(sorted(not_gating)[:8]) or "none registered"
            raise self._refuse(
                "push", args,
                f"NOTHING GATES THIS PUSH. The admission set for `push` is "
                f"{'empty' if state == 'EMPTY' else 'not set'}, so verdictLedger was "
                f"asked to certify {head[:12]} against zero requirements. A push "
                f"admitted against zero requirements is not a checked push; it is an "
                f"unchecked one with a receipt.",
                f"Promote at least one verdict type into config/admission.v1.json under "
                f"'push', and make sure a checker actually records that type against "
                f"the hash being pushed. The ledger has {len(not_gating)} registered "
                f"type(s) available to promote: {named}. Registering a type is free; "
                f"gating on one is the deliberate act — which is why the empty set "
                f"cannot be treated as 'nothing required'.",
                reason=reason, target=target, refusal_class="gate")

        if not inv.get("ok", True) or not inv.get("allowed"):
            # ⚠ Print the ROWS, not a count. The ledger already renders this and it
            # is genuinely actionable; summarising it here would throw away the
            # remedy per group, and the remedies differ by an order of magnitude.
            rendered = inv.get("line") or json.dumps(inv, indent=2)[:2000]
            short = (f"{inv.get('blocking_count')}/{inv.get('commits_in_range')} "
                     f"commit(s) in {rev_range}"
                     if inv.get("commits_in_range") else head[:12])
            # ⚠⚠ NAME THE STALE-EARLIER-COMMITS SHAPE, BECAUSE ITS REMEDY IS NOT THE
            # OBVIOUS ONE AND THE GENERIC TEXT SENDS PEOPLE THE WRONG WAY. Coverage is
            # content-keyed, so an old commit's blobs never move and its verdicts stay
            # valid for it — EXCEPT that `evidence` points at the CHECKER, not at the
            # commit. Edit `tools/verify/*` or a brief, and every earlier commit in the
            # same range cites a checker that no longer exists: green when made, stale
            # now, through no change of theirs. Measured 2026-08-30 on 2dc895e4 — five
            # STALE, zero missing. Told only "record the verdicts", a caller goes hunting
            # for a recording bug that is not there.
            #
            # ⛔ AND THE HEAL CALL IT NAMES MUST ASK THE QUESTION THE LEDGER ASKED. Until
            # 2026-09-13 this said heal_plan(action='push') for the earlier commits. The ledger
            # judges those against the COMMIT set, so that call priced them against the push
            # set instead. Measured on ZeroParadox ddce643e: action='push' listed
            # adversary+editorial as `blocked`, action='commit' did not, and can_push had
            # failed=[] at every intermediate. A caller reported ten commits of review FAILs as
            # the reason for a refusal they had no part in. ⚠ The old text also said
            # "11/19 by construction"; live the rows read 15-17/17, so it no longer prints a count.
            commits = inv.get("commits") or []
            tip_ok = any(c.get("is_tip") and c.get("complete") for c in commits)
            stale_under = [c for c in commits
                           if not c.get("is_tip") and not c.get("complete")
                           and (c.get("stale") or [])]
            extra = ""
            if tip_ok and stale_under:
                worst = ", ".join(sorted(stale_under[0].get("stale") or [])[:5])
                extra = (
                    f"\n\n⚠ THE TIP IS COMPLETE AND {len(stale_under)} EARLIER COMMIT(S) ARE "
                    f"STALE — e.g. {stale_under[0]['commit'][:8]}: {worst}. **That is almost "
                    f"never a recording failure, so do not go looking for one** — those commits "
                    f"recorded plenty. For each earlier commit call heal_plan(action='commit', "
                    f"ref=<that commit>, admission=<requirements(action='commit')>): it reports "
                    f"`subjects_stale` and `evidence_stale` SEPARATELY, which is the distinction "
                    f"that tells you what to do.\n"
                    f"  ⚠ action='commit', NOT 'push', for anything under the tip. The ledger "
                    f"judges intermediates against the COMMIT set; asking with 'push' prices them "
                    f"against push-only review types that do not gate them, and lists those FAILs "
                    f"as `blocked` work this push never required.\n"
                    f"  · subjects_stale — the covered files changed. Ordinary, expected, and the "
                    f"common case. Re-run those checkers and record; measured 2026-08-30 the six "
                    f"usual suspects re-run in 16.1s total.\n"
                    f"  · evidence_stale — the CHECKER or BRIEF moved, so verdicts died for files "
                    f"that did not change. Same remedy, different cause; worth knowing which so "
                    f"you do not go hunting content that never moved.\n"
                    f"⚠ SQUASHING IS NOT THE REMEDY FOR EITHER, and gitRobot has none. "
                    f"Rewriting history on every push to satisfy a rule that "
                    f"exists BECAUSE intermediate commits are permanent is self-defeating. ⚠ NOTE "
                    f"the standing defect behind this: some mechanical steps in the commit set are "
                    f"recorded only against the TIP rather than at precommit, so intermediates go "
                    f"stale on them by construction — the STALE line above names which. "
                    f"Recording them at precommit is the fix; healing them by hand each time is "
                    f"the workaround.")
            raise self._refuse(
                "push", args,
                f"verdictLedger reports the admission set is not satisfied for "
                f"{short}.\n\n{rendered}",
                "Every required verdict must be recorded and passing for the EXACT hash "
                "being pushed. This is not advisory and there is no flag that skips it — "
                "a push allowed while the ledger said 0/19 is the failure this gate "
                "exists to prevent." + extra,
                reason=reason, target=target, refusal_class="gate")
        return inv

    def _lossless_reconcilable(self, target_rev: str) -> dict:
        """Colliding paths whose working copy IS ALREADY the merge result. Proven, not asserted.

        ⛔⛔ WHY THIS EXISTS. Measured 2026-09-11: the consumer committed four files through the
        gate in a worktree (f6a19d2, 11/11 checks green), then could not carry the SHA back --
        their working tree held copies BYTE-IDENTICAL to what that commit contains, and git
        refuses a merge that would overwrite local changes REGARDLESS of whether the overwrite
        would change anything. Git compares against HEAD, never against the merge result. Every
        exit was a Tier 1 operation this server refuses, and they correctly declined to
        hand-roll one: "the work provably exists in f6a19d2" is the argument every bypass makes.

        ⭐ THE DIFFERENCE BETWEEN THIS AND A BYPASS IS THAT NOTHING CAN BE LOST, AND IT IS
        PROVED BY HASH RATHER THAN BELIEVED. Two conditions, per path, both required:

            HEAD:path == BASE:path    HEAD has not touched it since the merge base, so the
                                      merge takes the TARGET's version wholesale -- which makes
                                      the target blob the merge RESULT for this path
            worktree  == TARGET:path  the working copy is ALREADY that result

        When both hold, restoring the path from HEAD and letting the merge write the target blob
        back is a NET-ZERO CHANGE to the bytes on disk. ⚠ If EITHER fails for ANY path, nothing
        is reconciled and the refusal stands -- this cannot be aimed at content that would be
        lost, which is what keeps it from being an `allow_dirty` flag with a longer name.
        """
        base = self.git.run(["merge-base", "HEAD", target_rev], timeout=60)
        if not base.ok:
            return {"reconcilable": [], "blocked": [], "reason": "no merge base"}
        base_rev = base.output.strip().splitlines()[0].strip() if base.output.strip() else ""
        if not base_rev:
            return {"reconcilable": [], "blocked": [], "reason": "no merge base"}

        def _names(args):
            r = self.git.run(args, timeout=120)
            return {ln.strip() for ln in (r.output or "").splitlines() if ln.strip()} if r.ok else set()

        # ⚠ COMPUTED, NOT PARSED OUT OF GIT'S ERROR TEXT. That message is locale-dependent and
        # its layout is not a contract; the two path sets are.
        unstaged = _names(["diff", "--name-only"])
        touched = _names(["diff", "--name-only", "HEAD", target_rev])
        colliding = sorted(unstaged & touched)
        if not colliding:
            return {"reconcilable": [], "blocked": [], "reason": "no colliding paths"}

        def _blob(rev, path):
            r = self.git.run(["rev-parse", "%s:%s" % (rev, path)], timeout=30)
            return r.output.strip() if r.ok else None

        ok_paths, blocked = [], []
        for path in colliding:
            head_b, base_b, targ_b = _blob("HEAD", path), _blob(base_rev, path), _blob(target_rev, path)
            wt = self.git.run(["hash-object", "--", path], timeout=30)
            wt_b = wt.output.strip() if wt.ok else None
            if head_b and base_b and targ_b and wt_b and head_b == base_b and wt_b == targ_b:
                ok_paths.append({"path": path, "blob": wt_b})
            else:
                blocked.append({"path": path,
                                "head_is_base": bool(head_b and base_b and head_b == base_b),
                                "worktree_is_target": bool(wt_b and targ_b and wt_b == targ_b)})
        return {"reconcilable": ok_paths, "blocked": blocked, "base": base_rev}

    def _carried_forward(self, target, *, limit: int = 20) -> dict:
        """What the working tree holds that this operation will NOT commit. A REPORT.

        ⭐ Tim, 2026-09-10, on the dirty-tree block: "maybe documentation when files are
        carried forward at most .. but blocking them... that's bad design."

        ⚠ COUNTS ALONE WERE NOT ENOUGH AND A LIST ALONE IS TOO MUCH. `tree_state()`
        deliberately records counts, because "a 1000-line status dump per record would bury
        the signal it exists to keep" — but a count cannot tell a reader WHICH files rode
        along, which is the entire point of documenting instead of blocking. So this is a
        BOUNDED list with the remainder counted, and it is split by the convention above.
        """
        expected, work = [], []
        for line in target.porcelain():
            path = line[3:].strip().strip('"')
            if not path:
                continue
            bucket = expected if any(fnmatch(path, pat) for pat in self._SESSION_STATE) else work
            bucket.append(path)
        return {
            "expected_local": expected[:limit],
            "expected_local_total": len(expected),
            "uncommitted_work": work[:limit],
            "uncommitted_work_total": len(work),
            "truncated": len(expected) > limit or len(work) > limit,
            "note": ("These paths were in the working tree and are NOT part of what this "
                     "operation recorded or published. "
                     "⚠ For a MERGE, carrying forward is a statement about paths the merge does NOT "
                     "touch: an unstaged change to a path the merge must update makes "
                     "git refuse before it begins. "
                     "`expected_local` matched the expected-local-state convention; "
                     "`uncommitted_work` did not, and is work that is still uncommitted."),
        }

    # -- branch movement: refused while the tree is dirty ----------------------

    def _require_clean(self, op: str, args: Any, what: str, *,
                       reason: Optional[str] = None) -> None:
        """Refuse a branch-moving operation while uncommitted work is present.

        ⚠ NOTE A DELIBERATE DIVERGENCE FROM THE SPEC. §3 says these refuse "unless
        explicitly acknowledged". No acknowledgement parameter was built, because
        an acknowledgement flag is shaped exactly like the `force` / `allow_dirty`
        parameters §6 requires to stay ABSENT — and absence is the property that
        makes the whole design hold. The escape is not a flag, it is an action:
        commit the work, or take a worktree. Both leave the uncommitted work
        somewhere a person can still find it, which an acknowledged switch does
        not.

        Git already refuses the cases that would *overwrite* a file. What this
        catches is the quieter one: carrying uncommitted work across a branch
        change, so it ends up committed on a branch it was never written for.
        """
        # ⭐⭐ THE ARC STATE FILE IS NOT DIRT. It is TRACKED so every worktree inherits the
        # default, and DESIGNED to be modified locally and never committed — `worktree add`
        # seals it with `--skip-worktree` precisely so its bumps stay invisible to git.
        #
        # ⛔ BUT NOTHING CREATES THE MAIN CHECKOUT, so nothing seals it there, and a round bump
        # in the main tree reads as ordinary dirtiness. Measured 2026-09-03: `gate_round.json`
        # at round 1 in the main checkout, and **the next `merge` would have refused** — which
        # is exactly what an arc does at the end, so the arc flow would have blocked itself on
        # its own bookkeeping.
        #
        # ⚠ Counting it as dirt is the same category error as counting a build cache: a file
        # whose whole contract is "differs locally, never commits" is not uncommitted WORK.
        # Nothing is weakened — the commit backstop still refuses a STAGED non-zero round, and
        # `status` still reports the file honestly. Only the branch-moving guard stops treating
        # expected local state as a reason to refuse.
        blocking = [ln for ln in self.git.porcelain()
                    if ln[3:].strip().strip('"') != self._ARC_STATE]
        if not blocking:
            return
        tree = self.git.tree_state()
        raise self._refuse(
            op, args,
            f"{what} while the tree is dirty ({tree['staged']} staged, "
            f"{tree['unstaged']} unstaged, {tree['untracked']} untracked). Uncommitted "
            f"work would either block the operation or be carried onto another branch "
            f"and later committed where it was never written.",
            "Either commit the work first (stage(paths=[…]) then commit(...)), or do this "
            "on a private checkout: worktree(action='add', ref=<ref>). There is no "
            "acknowledgement flag — the escape is an action that keeps your work "
            "findable, not a parameter that waves it through.",
            reason=reason, refusal_class="operational"
        )

    def switch(self, branch: str, *, create: bool = False,
               reason: Optional[str] = None) -> dict:
        """Move HEAD to another branch. Refused while the tree is dirty."""
        if not branch or branch.startswith("-"):
            raise UsageError(f"{branch!r} is not a branch name")
        args = {"branch": branch, "create": create}
        self._require_clean("switch", args, f"switching to {branch!r}", reason=reason)
        argv = ["switch", "-c", branch] if create else ["switch", branch]
        result = self.git.run(argv, timeout=300)
        return self._receipt("switch", args, "allowed" if result.ok else "failed",
                             reason=reason, detail=result.output,
                             extra={"output": result.output, "ok": result.ok})

    def merge(self, branch: str, *, reason: str) -> dict:
        """Merge another branch into HEAD. GATED like any other commit.

        ⭐ A DIRTY TREE DOES NOT BLOCK THIS, AND THE RECEIPT SAYS WHAT RODE ALONG.
        Uncommitted work is carried forward untouched and listed in the receipt's
        `carried_forward`, split into `expected_local` (matching the expected-local-state
        convention) and `uncommitted_work`. A STAGED change is refused -- by GIT, not by
        gitRobot -- because `--no-commit` would sweep the index into the merge commit; that
        refusal is classified separately from a content conflict, because the remedies are
        opposites.

        No `--no-verify`, no `--squash`, no strategy overrides: a merge that needs
        those is a decision, not a mechanical step.

        ⛔⛔ A MERGE IS A COMMIT, AND THIS ONE USED TO SKIP THE COMMIT GATE ENTIRELY.
        `commit` runs `pre-commit` and refuses on failure; `merge --no-ff` created a
        commit — with a tree no checker had ever seen — and ran nothing. Tim's whole
        premise for this server, 2026-09-03: *"if we do this right, the only way that
        you're ever going to have a commit done is inside of this dedicated MCP server
        right?"* It was, and the gate still had a door in it.

        ⚠ THE PUSH GATE IS NOT A SUBSTITUTE, and reasoning that it is was the trap. A
        merge commit missing coverage does block at push time — but that is the arc
        already polluted, and under the `tip_green` bar a green tip can carry forgiven
        intermediates. Catching it at push means catching it after the thing the gate
        exists to prevent has happened.

        ⭐ `--no-commit` IS WHAT MAKES THIS CHECKABLE. Gating the tree BEFORE the merge
        would verify content the merge is about to replace — the check and the act about
        different objects, which is the defect class this project has spent a week
        removing and which the `commit` worktree fix already had to correct once. So the
        merge is performed into the index WITHOUT a commit, the gate runs on the RESULT,
        and the commit happens only if it passes. `git merge --abort` restores the clean
        tree `_require_clean` just guaranteed.
        """
        if not branch or branch.startswith("-"):
            # ⚠⚠ `branch` ACCEPTS ANY COMMIT-ISH — a sha, a tag, a detached HEAD's commit.
            # Only empty or a `-` prefix is refused; git resolves the rest.
            # ⛔ THE NAME COST A WORKFLOW. Measured 2026-09-08: the consumer was implementing
            # D1 (a reviewer authors its fix in its own worktree, the carrier brings it back)
            # and could not find the sanctioned route. `worktree(action='add')` hardcodes
            # `--detach`, so there IS no branch to name, and `switch` takes no worktree. They
            # stopped and asked rather than guess on a branch with five unpushed commits —
            # right call, and the answer was here all along behind a parameter name and a
            # docstring that both said "branch". A contract that UNDERSTATES what it accepts
            # makes a valid route invisible; same shape as `validate` advertising V1-V18.
            raise UsageError(
                f"{branch!r} is not a valid merge target. Pass a branch name, a tag, or a "
                f"COMMIT SHA — anything git resolves to a commit. A worktree from "
                f"worktree(action='add') is DETACHED, so carry its commit sha back rather "
                f"than looking for a branch name it never had.")
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("merge requires a non-empty reason")
        args = {"branch": branch}
        # ⛔⛔ ONE MERGE AT A TIME, AND A MERGE THAT IS RUNNING SAYS SO. Measured 2026-10-03
        # 12:37:56Z: a gitRobot restart killed a consumer merge MID-GATE. It had run
        # `merge --no-commit`, so MERGE_HEAD existed; merge wrote no audit row until its END, so
        # the dead call left NO trace; `in_flight` did not track merge, so the restart had nothing
        # to check. The retry 3 s later met git's "MERGE_HEAD exists", fell into the CONFLICT
        # branch, aborted the dead call's state BY ACCIDENT and reported "did not apply cleanly"
        # — a true outcome with the wrong cause, handing the caller a content-conflict remedy.
        # And with no lock, a second CONCURRENT merge would have aborted a LIVE one the same way.
        if not self._merge_lock.acquire(blocking=False):
            raise self._refuse(
                "merge", args, "another merge() is running in this server right now.",
                "Wait for it: status()'s in_flight.merge shows it while it runs. "
                "A second merge would meet its MERGE_HEAD and, before this guard, abort it.",
                # ⛔ NEVER the running merge's run_id, even from its own thread (a re-entrant
                # call): this row is about the REFUSED call, and carrying run 1's id would make
                # it run 1's terminal row — so a run 1 that then died would read `concluded`.
                reason=reason, own_run=False, refusal_class="operational")
        try:
            recovered = self._recover_interrupted_merge(args, reason)
            run_id = _refusal_id("merge", f"{branch}|{self.git.head()}|{self.audit.count()}")
            self.audit.append(
                actor=self.actor, op="merge", args=args, decision="started",
                repo=str(getattr(self.git, "repo", "") or ""),
                head=self.git.head(), branch=self.git.branch(), tree=self.git.tree_state(),
                reason=reason, run_id=run_id,
                detail=f"merge of {branch!r} started; a terminal merge row follows unless the "
                       f"process dies")
            self._merge_running = {"run_id": run_id, "started_at": _now_iso(),
                                   "thread": threading.get_ident()}
            out = self._merge_body(branch, args, reason)
            if recovered:
                out["recovered_interrupted_merge"] = recovered
            return out
        finally:
            self._merge_running = None
            self._merge_lock.release()

    @property
    def _merge_running(self) -> Optional[dict]:
        """The running merge, shared by every GitRobot on this repo in this process."""
        return self._shared["merge_running"][0]

    @_merge_running.setter
    def _merge_running(self, value: Optional[dict]) -> None:
        self._shared["merge_running"][0] = value

    def _own_run_id(self, op: str) -> Optional[str]:
        """The running merge's run_id — ONLY for a row written by the thread that owns it.

        ⛔ PAIRED BY RUN_ID, NEVER BY ORDER. The first cut called "any merge row after a started
        row" its terminal row, and two real rows break that: the BUSY refusal a concurrent call
        writes, and the refusal `_recover_interrupted_merge` writes over a dead run. Either would
        have made a dead merge read `concluded`. And the owner check matters as much: the busy
        refusal is written WHILE `_merge_running` is set, from another thread.

        ⚠ AN UNDERSTOOD SURVIVOR, KEPT ON PURPOSE (measured 2026-10-03). Deleting the thread
        check alone fails no test: the only merge row any OTHER thread writes today is the busy
        refusal, which already passes `own_run=False`. Deleting BOTH is killed by the cross-
        thread test. It stays because the next row someone adds from another thread will not
        remember `own_run`, and this is what keeps that row from closing a run it never saw."""
        live = getattr(self, "_merge_running", None)
        if op == "merge" and live and live.get("thread") == threading.get_ident():
            return live["run_id"]
        return None

    def _merge_dangling_started(self) -> Optional[dict]:
        """The LAST merge `started` row, if no other row carries its run_id; else None."""
        started = self.audit.last_where(op="merge", decision="started")
        if started is None or not started.get("run_id"):
            return None
        rid = started["run_id"]
        concluded = any(r.get("decision") != "started"
                        for r in self.audit.rows({"op": "merge", "run_id": rid}))
        return None if concluded else started

    def merge_status(self) -> dict:
        """running / concluded / died / none — the merge half of `in_flight`.

        ⭐ `died` is the state that was missing on 2026-10-03: a `started` row with no terminal row
        and no live call. Its MERGE_HEAD, if still present, is the dead call's, not a conflict."""
        live = getattr(self, "_merge_running", None)
        if live:
            return {"state": "running", "run_id": live["run_id"],
                    "started_at": live["started_at"]}
        started = self._merge_dangling_started()
        if started is None:
            last = self.audit.last_where(op="merge")
            return {"state": "concluded" if last else "none",
                    "decision": (last or {}).get("decision"), "ts": (last or {}).get("ts")}
        return {"state": "died", "run_id": started.get("run_id"),
                "started_at": started.get("ts"), "pid": started.get("pid"),
                "merge_head_present": self.git.run(
                    ["rev-parse", "-q", "--verify", "MERGE_HEAD"]).ok,
                "note": "a merge started and never wrote a terminal row — the server died or the "
                        "call raised mid-merge. The next merge() recovers it when that is "
                        "provably lossless, and refuses naming it when it is not."}

    def _recover_interrupted_merge(self, args: dict, reason: str) -> Optional[dict]:
        """Handle a MERGE_HEAD that exists BEFORE this call — never as a content conflict.

        ⭐ LOSSLESS ONLY. `git merge --abort` cannot always reconstruct uncommitted changes that
        predated the merge (git's own documentation says so). So it is run ONLY when the dead
        call's `started` row recorded a tree with nothing staged and nothing unstaged — then
        there were no pre-merge changes to lose, and aborting restores exactly the started HEAD.
        Anything else REFUSES: a MERGE_HEAD with no gitRobot `started` row is not ours (a human
        merge), and one over recorded uncommitted work is not provably lossless."""
        if not self.git.run(["rev-parse", "-q", "--verify", "MERGE_HEAD"]).ok:
            return None
        dangling = self._merge_dangling_started()
        tree = (dangling or {}).get("tree") or {}
        clean_at_start = (dangling is not None
                          and tree.get("staged") == 0 and tree.get("unstaged") == 0)
        if not clean_at_start:
            why = ("no gitRobot merge left it — it is not this server's to undo"
                   if dangling is None else
                   f"the interrupted merge (run {dangling.get('run_id')}, started "
                   f"{dangling.get('ts')}) began over uncommitted work ({tree}), and "
                   f"`merge --abort` cannot always reconstruct that")
            raise self._refuse(
                "merge", args,
                f"a merge is ALREADY IN PROGRESS in the main checkout (MERGE_HEAD exists) and "
                f"it is NOT a content conflict from this call: {why}.",
                "A human resolves this one: inspect `git status` in the main checkout, save any "
                "uncommitted work you want to keep, then `git merge --abort` (or finish that merge "
                "by hand). Then call merge() again. Retrying without that will refuse the same way.",
                reason=reason, refusal_class="operational")
        aborted = self.git.run(["merge", "--abort"], timeout=300)
        head_now = self.git.head()
        info = {"run_id": dangling.get("run_id"), "started_at": dangling.get("ts"),
                "started_head": dangling.get("head"), "head_after_abort": head_now,
                "aborted": aborted.ok}
        self.audit.append(
            actor=self.actor, op="merge", args=args,
            decision="allowed" if aborted.ok else "failed",
            repo=str(getattr(self.git, "repo", "") or ""), head=head_now,
            branch=self.git.branch(), tree=self.git.tree_state(), reason=reason,
            run_id=dangling.get("run_id"),
            detail=("RECOVERED an interrupted merge: the dead call's MERGE_HEAD was aborted over a "
                    "tree its started row recorded clean, so nothing could be lost: %s" % (info,)))
        if not aborted.ok or head_now != dangling.get("head"):
            raise self._refuse(
                "merge", args,
                f"an interrupted merge was found and `git merge --abort` did not restore the "
                f"HEAD it started from ({info}).",
                "A human inspects the main checkout before anything else merges.",
                reason=reason, refusal_class="operational")
        return info

    def _merge_body(self, branch: str, args: dict, reason: str) -> dict:
        # ⛔⛔ MERGE NO LONGER REFUSES A DIRTY TREE, AND GIT IS WHY IT DOES NOT NEED TO.
        # Measured 2026-09-10 in a scratch repo, because reasoning from the analogue is the
        # defect this file keeps finding:
        #
        #   UNSTAGED change to an unrelated file -> git ALLOWS the merge
        #                                           "Automatic merge went well; stopped
        #                                            before committing as requested"
        #   STAGED   change to an unrelated file -> git REFUSES it ITSELF
        #                                           "Your local changes to the following
        #                                            files would be overwritten by merge"
        #
        # So the dangerous case — a dirty INDEX, whose contents `--no-commit` would sweep
        # into the merge commit — is already refused by git, and the safe case was the only
        # thing this guard was still stopping. ⭐ `_require_clean`'s own docstring said as
        # much all along: "Git already refuses the cases that would overwrite a file."
        #
        # ⚠ AND THE RATIONALE NEVER FIT MERGE ANYWAY. It is "carried across a branch change,
        # so it ends up committed on a branch it was never written for" — but a merge brings
        # another branch INTO HEAD and leaves you where you were. switch is
        # unchanged; this was a grouping error, not a relaxation.
        #
        # Tim, 2026-09-10: "maybe documentation when files are carried forward at most ..
        # but blocking them... that's bad design."
        carried = self._carried_forward(self.git)
        reconciled = []
        # the BASE of "what did this merge import" — read before git moves anything
        pre_merge = self.git.head()

        merged = self.git.run(["merge", "--no-ff", "--no-commit", branch], timeout=600)

        # ⚠ MERGE_HEAD IS THE HONEST TEST FOR "A MERGE IS IN PROGRESS", not the output
        # text. `--no-commit` on an up-to-date branch exits 0, prints "Already up to
        # date.", and stages nothing — matching that string would break under any locale,
        # and a `commit` on an empty index would then fail for a reason that has nothing
        # to do with the merge.
        in_progress = self.git.run(["rev-parse", "-q", "--verify", "MERGE_HEAD"]).ok

        if not merged.ok:
            if in_progress:
                # ⚠ LEAVING THE CONFLICT IN PLACE WOULD BRICK THE SERVER. Every
                # branch-moving op here requires a clean tree, so a conflicted checkout
                # refuses commit, switch and merge alike — each with a
                # "tree is dirty" message that names the symptom and not the cause. And
                # gitRobot has no conflict-resolution path to offer, so it cannot be the
                # thing that left one behind.
                self.git.run(["merge", "--abort"], timeout=300)
            # ⛔⛔ A DIRTY INDEX IS NOT A CONFLICT, AND SENDING IT THE CONFLICT REMEDY WOULD BE
            # A TRUE MESSAGE ABOUT THE WRONG OBJECT. Now that merge no longer refuses a dirty
            # tree itself, git's own refusal is what a caller meets -- and git uses "Your local
            # changes to the following files would be overwritten by merge" for a dirty INDEX,
            # not only for a content conflict. Measured 2026-09-10: a STAGED change to an
            # UNRELATED file produces exactly that string, with no MERGE_HEAD.
            #
            # The remedies are OPPOSITES. A conflict needs a human decision in a private
            # checkout. A dirty index needs commit(...) or unstage(...) and the same merge
            # again. Handing the conflict advice to a staged file sends the caller to resolve
            # a conflict that does not exist.
            if "would be overwritten by merge" in (merged.output or "") and not in_progress:
                # ⛔⛔ THREE CASES SHARE ONE GIT MESSAGE AND THE FIRST VERSION MODELLED TWO.
                # Found by the ZeroParadox session ~1h after the dirty-tree block was removed,
                # with the refusal body: they unstaged everything (`staged: 0`, from a receipt
                # ONE CALL EARLIER), merged, and were told THE INDEX IS DIRTY and to "clear the
                # index" -- which they had just done. The named cause was false and the remedy
                # was a no-op that loops.
                #
                # ⚠ AND MY OWN CHANGE MADE IT REACHABLE: relaxing the dirty-tree block invites
                # merging with a dirty tree, which is exactly when this fires. The fix admitted
                # the defect.
                #
                # THE DISCRIMINATOR IS THE INDEX ITSELF, NOT THE MESSAGE TEXT. Measured in a
                # scratch repo 2026-09-11:
                #   STAGED change, unrelated path   -> diff --cached DIRTY -> commit or unstage
                #   UNSTAGED change to a path the merge MUST UPDATE
                #                                   -> diff --cached CLEAN -> unstaging is a
                #                                      no-op; the collision is with the WORKING
                #                                      TREE and git refuses before starting
                # Both print "Your local changes ... would be overwritten by merge" and neither
                # leaves a MERGE_HEAD, so the text alone cannot separate them.
                # ⚠ `self.git`, not `target`: merge acts on the MAIN repo and has no
                # `target` binding. The first draft used push's variable name -- the
                # analogue defect in miniature, caught by the test rather than by reading.
                # ⛔ A FOURTH VARIANT SHARES THE SAME MESSAGE FAMILY: an UNTRACKED file the
                # merge would CREATE. git says "The following untracked working tree files
                # would be overwritten by merge" -- not "Your local changes". Its remedy is
                # neither unstage nor commit: the file is not in git at all, so it must be
                # moved or deleted. Found 2026-09-11 when a test fixture produced it and the
                # unstaged-collision text described it wrongly, which is the same defect this
                # whole branch exists to fix, one variant further out.
                if "untracked working tree files" in (merged.output or ""):
                    raise self._refuse(
                        "merge", args,
                        f"git refused to merge {branch!r} because UNTRACKED files in the "
                        f"working tree occupy paths this merge would create. They are not in "
                        f"git, so nothing has them but the disk. Nothing was merged:"
                        f"{chr(10)}{chr(10)}{merged.output[-2000:]}",
                        "Move or delete the named files, then merge again. unstage(...) and "
                        "commit(...) do not apply -- an untracked file is in neither the index "
                        "nor HEAD. If you want to KEEP them, move them outside the repository "
                        "first: this server will not delete an untracked file for you.",
                        reason=reason, refusal_class="operational"
                    )
                index_dirty = not self.git.run(
                    ["diff", "--cached", "--quiet"], timeout=30).ok
                if index_dirty:
                    raise self._refuse(
                        "merge", args,
                        f"git refused to merge {branch!r} because the INDEX is dirty -- staged "
                        f"content that --no-commit would sweep into the merge commit. NOT a "
                        f"content conflict, and nothing was merged:"
                        f"{chr(10)}{chr(10)}{merged.output[-2000:]}",
                        "commit(...) the staged work if it belongs on this branch, or "
                        "unstage(paths=[...]) if it does not, then merge again. Unstaged "
                        "changes to paths this merge does NOT touch are carried forward and "
                        "are listed in the receipt.",
                        reason=reason, refusal_class="operational"
                    )
                # ⭐⭐ BEFORE REFUSING: ARE THE COLLIDING COPIES ALREADY THE MERGE RESULT?
                # If every colliding path is byte-identical to what the merge would write, then
                # restoring from HEAD and re-merging changes NOTHING on disk -- so refusing
                # costs the caller the operation and protects no bytes. Proven per path by
                # hash; if ANY path fails, nothing is touched and the refusal stands.
                recon = self._lossless_reconcilable(branch)
                if recon["reconcilable"] and not recon["blocked"]:
                    paths = [e["path"] for e in recon["reconcilable"]]
                    restored = self.git.run(["checkout", "HEAD", "--", *paths], timeout=300)
                    if restored.ok:
                        merged = self.git.run(
                            ["merge", "--no-ff", "--no-commit", branch], timeout=600)
                        in_progress = self.git.run(
                            ["rev-parse", "-q", "--verify", "MERGE_HEAD"]).ok
                        reconciled = recon["reconcilable"]
                if not merged.ok and not in_progress:
                    # ⛔⛔ NAME THE PREDICATE, NOT THE SITUATION. `MSGSPEC-1`, ZeroParadox
                    # 2026-09-20: this text said the working copies' "content is NOT what the
                    # merge would produce", and a reader took that as GIT'S TEST — concluding
                    # that making the content equal the merge result would satisfy git. **It
                    # would not.** Git's `verify_uptodate` compares the worktree to the INDEX;
                    # it refuses an overwrite of a dirty path regardless of whether the
                    # overwrite would change anything. That sentence describes the precondition
                    # of gitRobot's OWN lossless reconcile, one paragraph up, and nothing said
                    # so. **A message that can be read as a spec will be**, and the author is
                    # better placed to fix it than every future reader is to resist it.
                    #
                    # ⚠ THE CORRECT PREDICATE WAS ALREADY WRITTEN — in `_lossless_reconcilable`'s
                    # docstring: *"git compares against HEAD, never against the merge result."*
                    # True, ten lines away, in the one place the reader of a refusal never looks.
                    _why = ""
                    _blocked = (recon or {}).get("blocked") or []
                    if _blocked:
                        _nb = [b["path"] for b in _blocked if not b.get("worktree_is_target")]
                        _nh = [b["path"] for b in _blocked if not b.get("head_is_base")]
                        _why = (
                            f"{chr(10)}{chr(10)}gitRobot ALREADY TRIED the lossless reconcile "
                            f"(restore from HEAD, re-merge) and it does not apply here. It "
                            f"requires, per path, that HEAD has not touched the file since the "
                            f"merge base AND that the working copy is already byte-identical to "
                            f"the target blob. Failing: "
                            + (f"{len(_nb)} path(s) whose working copy differs from the target "
                               f"({', '.join(_nb[:3])}{'…' if len(_nb) > 3 else ''}); "
                               if _nb else "")
                            + (f"{len(_nh)} path(s) HEAD changed since the base "
                               f"({', '.join(_nh[:3])}{'…' if len(_nh) > 3 else ''})."
                               if _nh else ""))
                    raise self._refuse(
                        "merge", args,
                        f"git refused to merge {branch!r} because UNSTAGED changes in the "
                        f"WORKING TREE collide with paths this merge must update. "
                        f"⚠ GIT'S TEST IS worktree-vs-INDEX, NOT worktree-vs-merge-result: it "
                        f"refuses to overwrite a dirty path whether or not the overwrite would "
                        f"change the bytes, so making the content match what the merge installs "
                        f"does NOT clear this. The index is CLEAN, so unstaging changes nothing "
                        f"either. NOT a content conflict -- no merge was begun:"
                        f"{_why}"
                        f"{chr(10)}{chr(10)}{merged.output[-2000:]}",
                        "The colliding paths are named above. Either commit those edits so the "
                        "merge resolves against them -- commit(...) runs the gate, so that is "
                        "the honest route -- or make the change where their content is not "
                        "already modified: worktree(action='add') starts from a ref with a "
                        "clean tree. Unstaging does NOT help here, and neither does retrying: "
                        "git refuses before beginning, so there is nothing to resolve.",
                        reason=reason, refusal_class="operational"
                    )
            # ⚠ CONDITIONAL, BECAUSE THE RECONCILE ABOVE MAY HAVE RE-RUN THE MERGE SUCCESSFULLY.
            # The first draft left this raise unconditional, so a reconcile that WORKED still
            # reported a content conflict -- the fix's own success path falling into the failure
            # path. Caught by the new test, not by reading.
            if not merged.ok:
                raise self._refuse(
                    "merge", args,
                    f"merging {branch!r} did not apply cleanly, so nothing was merged and the "
                    f"tree was restored:\n\n{merged.output[-2000:]}",
                    "Resolve this outside the mechanical path: a conflict is a decision about "
                    "which content is correct, and gitRobot has no way to make that safely. "
                    "Take a private checkout — worktree(action='add', ref=<ref>) — resolve "
                    "there, commit through commit(...) so the gate still runs, and merge the "
                    "result.",
                    reason=reason, refusal_class="operational"
                )

        if not in_progress:
            # Nothing was merged, so there is nothing to gate and nothing to commit.
            return self._receipt("merge", args, "allowed", reason=reason,
                                 detail=merged.output,
                                 extra={"output": merged.output, "ok": True,
                                        "merged": False,
                                        "carried_forward": carried,
                                        "reconciled": reconciled,
                                        "imports_unjudged": {
                                            "state": "NOTHING_MERGED", "owed_count": 0,
                                            "prices": IMPORTS_UNJUDGED_SCOPE}})

        gate = self.gates.run("pre-commit")
        gate_records = [gate.record()]
        if not gate.passed:
            self.git.run(["merge", "--abort"], timeout=300)
            # ⛔⛔ A RECONCILE IS ONLY NET-ZERO IF THE MERGE COMPLETES, AND THIS PATH IS WHERE IT
            # DOES NOT. Reported by the ZeroParadox session 2026-09-11, who explicitly did NOT
            # ask for a change -- which is why it gets one. The reconcile restored four paths
            # from HEAD on the promise that the merge would write the target blobs straight
            # back; the gate then aborted, so it never did. Net effect: the caller's working
            # tree held LESS than before the call, and those edits existed ONLY in a DETACHED
            # commit anchored by a worktree that reaps at 48h.
            #
            # ⚠ "Nothing can be lost" was stated unconditionally and was conditional. The fix
            # is to make it unconditional rather than to footnote it: put the proved blobs
            # back. We know them exactly -- the reconcile recorded the blob id it verified --
            # so this restores the same bytes it removed, not an approximation of them.
            if reconciled:
                restored_back, failed_back = [], []
                for entry in reconciled:
                    r = self.git.run(
                        ["checkout", branch, "--", entry["path"]], timeout=120)
                    (restored_back if r.ok else failed_back).append(entry["path"])
                # ⚠ And the index must not keep what `checkout <rev> -- path` stages, or the
                # caller is left with a dirty INDEX they never created -- which is the one
                # state that blocks their next merge outright.
                if restored_back:
                    self.git.run(["reset", "-q", "HEAD", "--", *restored_back], timeout=120)
                reconcile_rollback = {"restored": restored_back, "failed": failed_back}
            else:
                reconcile_rollback = None
            self.audit.append(
                actor=self.actor, op="merge", args=args, decision="refused",
                repo=str(getattr(self.git, "repo", "") or ""),
                head=self.git.head(), branch=self.git.branch(),
                tree=self.git.tree_state(), gates=gate_records, reason=reason,
                run_id=self._own_run_id("merge"),
                # ⚠ `detail`, not an `extra=` kwarg: `_receipt` takes `extra`, `audit.append`
                # does NOT. The first draft invented one by analogy with the sibling call --
                # the read-the-analogue defect again, inside a fix for a mis-stated remedy.
                detail=("pre-commit gate did not pass on the merge result"
                        + ("; reconcile ROLLED BACK for %s" % (reconcile_rollback,)
                           if reconcile_rollback else "")), refusal_class="gate"
            )
            raise RefusalError(
                f"the pre-commit gate did not pass on the RESULT of merging {branch!r}, "
                f"so the merge was ABORTED and nothing was committed.\n\n"
                f"{gate.note or ''}\n{gate.output[-4000:]}",
                alternative=(
                    (("Your working tree also holds UNCOMMITTED changes to %d path(s). This "
                      "gate scans the WORKING TREE, so findings can originate there -- in "
                      "files present in NEITHER branch and not in the merge result. Check the "
                      "named paths against the finding list BEFORE editing either branch: "
                      "editing a commit that does not contain the finding cannot clear it. "
                      % len(carried.get("uncommitted_work") or []))
                     if (carried.get("uncommitted_work") or []) else "")
                    + f"Otherwise the findings are in the merged content, not necessarily in "
                    f"either branch alone — a merge can produce a tree neither side ever had; "
                    f"fix them on {branch!r} or on this branch and commit through commit(...), "
                    f"then merge again. There is no skip: a merge commit is a commit, and it "
                    f"is gated like one."
                    + (" ⚠ %d path(s) reconciled before this attempt have been RESTORED to "
                       "%s's content, so your working tree is as it was."
                       % (len(reconciled), branch) if reconciled else "")),
            )

        merge_run = (self._merge_running or {}).get("run_id")
        if merge_run:
            self._arm_attestation(merge_run, self.git)
        try:
            result = self.git.run(
                ["commit", "--no-edit"], timeout=600,
                env_extra=(gates_mod.hook_provenance_env("merge", merge_run) if merge_run
                           else None))
        finally:
            if merge_run:
                self._disarm_attestation(merge_run)
        imports = (self._imports_unjudged(pre_merge, self.git.head()) if result.ok else
                   {"state": "NOT_CHECKED", "owed_count": None,
                    "why": "the merge commit failed, so there is no merge to price",
                    "prices": IMPORTS_UNJUDGED_SCOPE})
        return self._receipt("merge", args, "allowed" if result.ok else "failed",
                             gates=gate_records, reason=reason, detail=result.output,
                             extra={"output": merged.output + result.output,
                                    "ok": result.ok, "merged": True,
                                    "carried_forward": carried,
                                    "reconciled": reconciled,
                                    "imports_unjudged": imports})

    def _admission_env(self, action: str) -> dict:
        """GITROBOT_ADMITTED for the hook. ⛔ An unreadable set is UNKNOWN, never `[]` — the
        hook must not be told "nothing is admitted" when gitRobot could not look."""
        try:
            admitted = ledger_client.admission_for(action)
        except Exception as exc:                      # noqa: BLE001 — never fail the push leg
            return gates_mod.admission_env(action, None, why=str(exc))
        return gates_mod.admission_env(action, admitted)

    def _imports_unjudged(self, pre: Optional[str], post: Optional[str]) -> dict:
        """What this merge brought in that no admitted step has judged — DISCLOSURE, never a gate.

        ⭐ ZeroParadox 2026-10-03, policy ratified by Tim: imported bytes that are UNCHANGED owe
        nothing (verdicts travel with blobs); genuinely UNJUDGED imported bytes are owed by the
        importing session, and the bill must show HERE rather than at push. Measured 2026-09-24:
        a session-start merge turned a two-file fix into a fourteen-signature bill nobody saw
        coming. The merge has already committed by now, so nothing here may refuse it.

        ⛔ UNKNOWN IS NEVER 0. An unreachable ledger, an unreadable admission set or an
        unresolvable HEAD each render `state: UNKNOWN, owed_count: None` — "could not tell" and
        "nothing owed" are different facts, and only one of them is safe to act on."""
        if not pre or not post:
            return {"state": "UNKNOWN", "owed_count": None,
                    "why": "HEAD could not be resolved before or after the merge",
                    "prices": IMPORTS_UNJUDGED_SCOPE}
        try:
            ans = ledger_client.owed(pre, post)
        except Exception as exc:                      # noqa: BLE001 — disclosure must not throw
            return {"state": "UNKNOWN", "owed_count": None, "base": pre, "tip": post,
                    "why": f"the ledger could not price the import: {exc}",
                    "prices": IMPORTS_UNJUDGED_SCOPE}
        if ans.get("owed_count") is None:
            return {"state": "UNKNOWN", "owed_count": None, "base": pre, "tip": post,
                    "why": ans.get("why") or "the ledger did not price the import",
                    "prices": IMPORTS_UNJUDGED_SCOPE}
        owed = ans.get("owed") or []
        return {"state": "KNOWN", "base": pre, "tip": post,
                "owed_count": ans["owed_count"],
                "paths": len(ans.get("owed_paths") or []),
                "by_step": ans.get("owed_by_step") or {},
                "owed": owed[:50], "owed_truncated": len(owed) > 50,
                "prices": IMPORTS_UNJUDGED_SCOPE}

    # -- remote state ----------------------------------------------------------

    def fetch(self, *, prune: bool = False, reason: Optional[str] = None,
              repo_mode: str = "main") -> dict:
        """Update remote-tracking refs. Touches no working file and no local branch.

        Mediated rather than a Tier 3 read only because it goes to the network and
        writes refs; it cannot destroy anything. It exists because an agent that
        cannot see that the remote moved will push into a surprise.
        """
        target = self._target(repo_mode)
        argv = ["fetch", "--prune", "origin"] if prune else ["fetch", "origin"]
        result = target.run(argv, timeout=300)
        return self._receipt("fetch", {"prune": prune, "repo": repo_mode},
                             "allowed" if result.ok else "failed",
                             reason=reason, detail=result.output,
                             extra={"output": result.output, "ok": result.ok}, target=target)

    # -- deletion: mediated and audited ---------------------------------------

    def branch_delete(self, name: str, *, reason: str) -> dict:
        """Delete a branch — SAFE delete only (`-d`), never `-D`.

        `-d` refuses a branch whose commits are not merged anywhere; `-D` discards
        them. gitRobot does not offer the second: the commits are only recoverable
        from the reflog, which expires, and nothing else here is willing to make a
        silent loss one flag away.
        """
        if not name or name.startswith("-"):
            raise UsageError(f"{name!r} is not a branch name")
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("branch_delete requires a non-empty reason")
        if name == self.git.branch():
            raise self._refuse(
                "branch_delete", {"name": name},
                f"{name!r} is the branch currently checked out.",
                "switch(branch=<other>) first, then delete it.", reason=reason, refusal_class="operational"
            )
        result = self.git.run(["branch", "-d", name])
        if not result.ok and "not fully merged" in result.output:
            raise self._refuse(
                "branch_delete", {"name": name},
                f"{name!r} has commits that are not merged anywhere, so deleting it "
                f"would strand them.",
                "If the work matters, merge it or tag it first (tag_create) — a tag keeps "
                "the commits reachable. gitRobot has no force-delete: recovering from one "
                "depends on the reflog, which expires.",
                reason=reason, refusal_class="policy"
            )
        return self._receipt("branch_delete", {"name": name},
                             "allowed" if result.ok else "failed",
                             reason=reason, detail=result.output,
                             extra={"output": result.output, "ok": result.ok})

    def _require_current_freeze(self, name: str, reason: str) -> None:
        """A tag may not be cut while the convergence freeze is excusing pin drift.

        ⭐⭐ Tim ruled 2026-09-26 that the freeze belongs at the ends of arcs, and the guard the
        ruling owes — the ZeroParadox session's phrasing — is that **an arc must not be able to
        CLOSE without its freeze being re-taken.** A tag is the one arc-close event this server
        can observe, so this is where that becomes enforced rather than asserted.

        ⚠⚠ AND THE LIMIT IS NAMED IN THE REFUSAL RATHER THAN IMPLIED AWAY: this catches an arc
        that closes WITH a release. An arc that closes without one is not covered and cannot be,
        because nothing emits an event for it. Claiming otherwise would be a control testing a
        proxy for the property — the shape that holds while the property fails.

        ⛔⛔ THIS IS NOT TAG ADMISSION GATING AND MUST NOT QUIETLY BECOME IT. Measured
        2026-09-26: `inventory()` is called with `"push"` and with nothing else, so gitRobot has
        never enforced the 23-step `tag` admission set at all — and the consumer's own workflow
        says so in terms: *"The gate cannot hook `gh release create` (no git event for tag
        creation), so enforcement is procedural."* Turning that on is a far larger decision than
        the freeze guard Tim authorised, so this reads ONE field and blocks on ONE condition.
        ⚠ A consequence worth stating: `copy_editor.actions: ["tag"]` was therefore enforced by
        nothing, which means today's widening to `["push","tag"]` did not move a gate from late
        to early — it made the panel binding for the first time.

        ⚠ AN UNREACHABLE LEDGER BLOCKS, per §"absence is never success", and that is a real new
        dependency for `tag_create` which had none. It is the correct direction: a tag is a
        permanent public marker that mints a DOI, and "I could not check the freeze" must not
        render as "the freeze is current".
        """
        try:
            pol = ledger_client.call("policy", {})
        except Exception as exc:                       # noqa: BLE001 - any transport failure
            raise self._refuse(
                "tag_create", {"name": name},
                f"the convergence freeze could not be read, so whether this arc's bar is "
                f"current is unknown ({exc}).",
                "Bring verdictLedger up and retry: `policy()` must answer, and its `bar` must "
                "not report an active pin exemption. A tag is permanent and mints a DOI, so an "
                "unverifiable freeze blocks rather than passes.", reason=reason, refusal_class="gate")
        bar = (pol or {}).get("bar") or {}
        ex = bar.get("pin_exemption") or {}
        if ex.get("active"):
            raise self._refuse(
                "tag_create", {"name": name},
                "this arc's convergence bar is green only because a pin substitution is being "
                "excused, and a tag closes the arc — so the freeze must be re-taken first.",
                "Re-freeze BOTH values in policy.convergence from the current registry, then "
                "cut the tag: frozen_rule_digest=%s and frozen_scope_digest=%s. ⚠ EDIT THE "
                "REGISTRY FIRST if you also intend to change it — `reason` is a served key "
                "inside the scope digest, so freezing and then editing leaves the checkpoint "
                "stale on arrival. ⚠ This guard sees a tag and nothing else: an arc that closes "
                "without a release is not covered by it."
                % ((bar.get("rule_digest") or "?")[:12],
                   (ex.get("scope_digest_now") or "?")[:12]),
                reason=reason, refusal_class="gate")

    # =========================================================================
    # Pull requests — OPEN, read STATUS, refresh the BODY of one we opened. Nothing else.
    # =========================================================================

    _PR_CONFIG = Path(__file__).resolve().parents[1] / "config" / "pull_requests.v1.json"
    # argv PREFIX for the GitHub CLI; a test points it at a fake. Never a shell string.
    gh_argv: list = ["gh"]

    def _pr_policy(self) -> list:
        """The allowed (head, base) pairs. ⛔ ABSENT OR UNREADABLE REFUSES — an agent opening
        pull requests as the owner's account is an outward-facing act, and "no list" must never
        read as "any pair"."""
        try:
            doc = json.loads(self._PR_CONFIG.read_text(encoding="utf-8-sig"))
            pairs = [(p["head"], p["base"]) for p in doc["allowed"]]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ConfigError(f"pull-request policy unreadable at {self._PR_CONFIG}: {exc}. "
                              f"Refusing rather than treating a missing list as permission.")
        if not pairs:
            raise ConfigError(f"pull-request policy at {self._PR_CONFIG} allows no pairs.")
        return pairs

    def _gh_repo(self) -> str:
        """owner/name from THIS repository's origin — passed to gh as --repo, so gh never
        guesses (a fork's upstream, a stale default) which repository it is acting on."""
        url = self.git.run(["remote", "get-url", "origin"]).stdout.strip()
        m = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", url)
        if not m:
            raise RepoError(f"origin is not a GitHub repository ({url!r}); pull_request needs one")
        return f"{m.group(1)}/{m.group(2)}"

    def _gh(self, args: list, timeout: int = 120) -> subprocess.CompletedProcess:
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1"}
        try:
            return subprocess.run([*self.gh_argv, *args], cwd=str(self.repo), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", env=env,
                                  timeout=timeout, shell=False)
        except FileNotFoundError as exc:
            raise RepoError("the GitHub CLI (`gh`) is not installed or not on PATH") from exc
        except subprocess.TimeoutExpired as exc:
            raise RepoError(f"gh {' '.join(args[:2])} timed out after {timeout}s") from exc

    def _own_prs(self, repo: str) -> set:
        """PR numbers THIS server opened in `repo`, from its own audit — the only PRs whose
        body it may rewrite."""
        own = set()
        for r in self.audit.rows({"op": "pull_request.open", "decision": "allowed"}):
            a = r.get("args") or {}
            if a.get("repo") == repo and isinstance(a.get("number"), int):
                own.add(a["number"])
        return own

    def _read_body_file(self, body_file: Optional[str]) -> Path:
        if not body_file:
            raise UsageError("body_file is required: the PR description comes from a FILE, "
                             "like a commit message, never from an inline string")
        path = Path(body_file)
        if not path.is_absolute():
            path = self.repo / path
        if not path.is_file():
            raise UsageError(f"body file not found: {path}")
        text = path.read_text(encoding="utf-8-sig")
        if not text.strip():
            raise UsageError(f"body file is empty: {path}")
        if len(text) > 60000:
            raise UsageError(f"body file is {len(text)} chars; GitHub caps a PR body at 65536")
        return path

    def pull_request(self, action: str, *, reason: str, head: Optional[str] = None,
                     base: Optional[str] = None, title: Optional[str] = None,
                     body_file: Optional[str] = None, number: Optional[int] = None) -> dict:
        """OPEN a pull request, read one's STATUS, or refresh the BODY of one this server opened.

        ⭐ Tim, 2026-10-03, asked in the consumer's session and confirmed in this one: agents had
        no route to open a PR — the consumer's hook denies `gh`, and their GitHub MCP is
        read-only — so promoting `illustrated` to `main` meant Tim pasting a draft by hand.

        ⛔ DELIBERATELY NARROW, because this acts on GitHub AS THE OWNER'S ACCOUNT:
          · no merge, approve, close, or edit of anyone else's PR — merging into main stays Tim's
          · (head, base) must be in config/pull_requests.v1.json; absent config REFUSES
          · `open` refuses unless the remote branch is EXACTLY the local head (nothing unpushed),
            and returns an existing open PR for the same pair instead of opening a second
          · `update_body` only for a PR this server's own audit says it opened
        """
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("pull_request requires a non-empty reason")
        if action not in ("open", "status", "update_body"):
            raise UsageError(f"unknown pull_request action {action!r}; expected open, status "
                             f"or update_body. There is no merge, approve or close by design.")
        repo = self._gh_repo()

        if action == "status":
            if not isinstance(number, int):
                raise UsageError("pull_request(action='status') requires number=<PR number>")
            res = self._gh(["pr", "view", str(number), "--repo", repo, "--json",
                            "number,url,state,isDraft,title,headRefName,baseRefName,headRefOid,"
                            "mergeable,mergeStateStatus,statusCheckRollup"])
            if res.returncode != 0:
                raise RepoError(f"gh pr view {number} failed: {(res.stderr or res.stdout)[-800:]}")
            pr = json.loads(res.stdout)
            local = self.git.run(["rev-parse", "--verify", "--quiet",
                                  pr.get("headRefName") or ""]).stdout.strip()
            pr["local_head"] = local or None
            pr["head_matches_local"] = (bool(local) and local == pr.get("headRefOid"))
            return {"ok": True, "op": "pull_request.status", "decision": "allowed",
                    "pull_request": pr}

        if action == "update_body":
            if not isinstance(number, int):
                raise UsageError("pull_request(action='update_body') requires number=<PR number>")
            path = self._read_body_file(body_file)
            args = {"action": action, "repo": repo, "number": number}
            if number not in self._own_prs(repo):
                raise self._refuse(
                    "pull_request.update_body", args,
                    f"PR #{number} in {repo} was not opened by this gitRobot, so its description "
                    f"is not this server's to rewrite.",
                    "Only PRs opened through pull_request(action='open') can be updated here. For "
                    "any other PR, the person who owns it edits the description.",
                    reason=reason, refusal_class="policy")
            res = self._gh(["pr", "edit", str(number), "--repo", repo, "--body-file", str(path)])
            return self._receipt("pull_request.update_body", args,
                                 "allowed" if res.returncode == 0 else "failed", reason=reason,
                                 detail=(res.stdout + res.stderr),
                                 extra={"ok": res.returncode == 0,
                                        "output": res.stdout + res.stderr,
                                        "pull_request": {"number": number, "repo": repo}})

        # -- open --------------------------------------------------------------
        if not (head and base and title and title.strip()):
            raise UsageError("pull_request(action='open') requires head, base and title")
        args = {"action": action, "repo": repo, "head": head, "base": base}
        if (head, base) not in self._pr_policy():
            raise self._refuse(
                "pull_request.open", args,
                f"{head} -> {base} is not an allowed pull-request pair in {self._PR_CONFIG.name}.",
                f"Allowed pairs: {self._pr_policy()}. Adding one is a policy edit to that file, "
                f"which is the owner's call — it acts on GitHub as their account.",
                reason=reason, refusal_class="policy")
        path = self._read_body_file(body_file)
        local = self.git.run(["rev-parse", "--verify", "--quiet", head]).stdout.strip()
        remote = self.git.run(["ls-remote", "origin", f"refs/heads/{head}"],
                              timeout=120).stdout.split()
        remote_sha = remote[0] if remote else ""
        if not local or local != remote_sha:
            raise self._refuse(
                "pull_request.open", args,
                f"origin's {head} is {remote_sha[:12] or 'ABSENT'} but local {head} is "
                f"{local[:12] or 'ABSENT'}, so a PR opened now would not show what you have.",
                f"push('{head}') first (it runs the gate), then open the PR. Measured with "
                f"ls-remote, i.e. the remote itself, not the local tracking ref.",
                reason=reason, refusal_class="operational")
        existing = self._gh(["pr", "list", "--repo", repo, "--head", head, "--base", base,
                             "--state", "open", "--json", "number,url,title"])
        if existing.returncode != 0:
            raise RepoError(f"gh pr list failed: {(existing.stderr or existing.stdout)[-800:]}")
        found = json.loads(existing.stdout or "[]")
        if found:
            pr = found[0]
            # `skipped` — the published value for "there was nothing to do" — not a new
            # `exists`: two names for one event is the mirror of one name for two
            return self._receipt("pull_request.open", {**args, "number": pr["number"]}, "skipped",
                                 reason=reason,
                                 detail=f"an open PR already exists for {head} -> {base}: {pr['url']}",
                                 extra={"ok": True, "pull_request": {**pr, "repo": repo,
                                                                     "opened_now": False}})
        res = self._gh(["pr", "create", "--repo", repo, "--head", head, "--base", base,
                        "--title", title, "--body-file", str(path)])
        url = next((ln.strip() for ln in (res.stdout or "").splitlines()
                    if re.match(r"https://github\.com/.+/pull/\d+", ln.strip())), None)
        num = int(url.rsplit("/", 1)[1]) if url else None
        ok = res.returncode == 0 and num is not None
        return self._receipt("pull_request.open", {**args, "number": num},
                             "allowed" if ok else "failed", reason=reason,
                             detail=(res.stdout + res.stderr),
                             extra={"ok": ok, "output": res.stdout + res.stderr,
                                    "pull_request": {"number": num, "url": url, "repo": repo,
                                                     "head": head, "base": base,
                                                     "head_sha": local, "opened_now": ok}})

    def tag_create(self, name: str, *, reason: str,
                   message_file: Optional[str] = None) -> dict:
        """Create an annotated tag. There is no tag deletion here.

        A tag that has been pushed is a public marker other things reference — in
        this project, releases mint permanent DOIs. Deleting one is not an agent
        decision, so the verb simply does not exist; a wrong tag is superseded by
        a corrected one.
        """
        if not name or name.startswith("-"):
            raise UsageError(f"{name!r} is not a tag name")
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("tag_create requires a non-empty reason")
        self._require_current_freeze(name, reason)
        if message_file:
            path = Path(message_file)
            if not path.is_absolute():
                path = self.repo / path
            if not path.exists():
                raise UsageError(f"message file not found: {path}")
            argv = ["tag", "-a", name, "--file", str(path)]
        else:
            argv = ["tag", "-a", name, "-m", reason]
        result = self.git.run(argv)
        return self._receipt("tag_create", {"name": name},
                             "allowed" if result.ok else "failed",
                             reason=reason, detail=result.output,
                             extra={"output": result.output, "ok": result.ok})

    def remove_files(self, paths: Sequence[str], *, reason: str,
                     cached: bool = False, repo_mode: str = "main") -> dict:
        """`git rm` on NAMED paths — same discipline as `stage`, no bulk form.

        ``cached=True`` untracks the file but leaves it on disk. Without it the
        file is deleted, so a path that has uncommitted modifications is refused:
        git would need `-f` to discard them, and `-f` is not available here.
        """
        paths = [str(p) for p in (paths or [])]
        if not paths:
            raise UsageError("remove_files requires at least one path")
        if not (isinstance(reason, str) and reason.strip()):
            raise UsageError("remove_files requires a non-empty reason")
        bulk = [p for p in paths if p in BULK_ADD_TOKENS]
        if bulk:
            raise self._refuse(
                "remove_files", {"paths": paths},
                f"{bulk[0]!r} would delete everything matching it from the tree.",
                "Name the files: remove_files(paths=['a.lean'], reason='…'). "
                "read(op='status') shows what is there.", reason=reason, refusal_class="policy"
            )
        escaped = [p for p in paths if p.startswith("-")]
        if escaped:
            raise UsageError(f"path {escaped[0]!r} looks like a flag; gitRobot passes "
                             f"paths only, never options, to git rm")
        target = self._target(repo_mode)
        argv = ["rm", "--cached", "--"] if cached else ["rm", "--"]
        result = target.run([*argv, *paths])
        if not result.ok and "local modifications" in result.output:
            raise self._refuse(
                "remove_files", {"paths": paths},
                "one of those files has uncommitted modifications, so deleting it "
                "would discard work that exists nowhere else.",
                "Commit or discard the modification deliberately first, or pass "
                "cached=True to untrack the file while leaving it on disk. gitRobot has "
                "no force flag for this.", reason=reason, refusal_class="policy"
            )
        return self._receipt("remove_files",
                             {"paths": paths, "cached": cached, "repo": repo_mode},
                             "allowed" if result.ok else "failed",
                             reason=reason, detail=result.output,
                             extra={"output": result.output, "ok": result.ok}, target=target)

    # -- §12j: the identity of what a caller is about to certify ---------------

    def ledger_subjects(self, observed: dict, ref: str = "INDEX") -> dict:
        """`{basis, subjects, skipped}` — what a gate may honestly claim it examined.

        ⚠⚠ IT VERIFIES; IT DOES NOT DERIVE, AND THAT INVERSION IS THE WHOLE POINT.
        `observed` is MANDATORY and maps path -> the blob id THE GATE ACTUALLY READ.
        ZeroParadox's `common.ledger_subjects` derives the blob from the index AT
        RECORD TIME instead, and for a mechanical checker that is sound: read and
        record are milliseconds apart in one process, and its worktree-vs-index fence
        closes the remainder.

        For a REVIEW agent the same call sits MINUTES after the read, and the
        guarantee does not transfer. The silent case, measured by ZeroParadox
        2026-08-25: agent reads blob X -> the file changes to Y AND IS STAGED -> at
        record time worktree == index == Y -> no fence fires -> the record names Y.
        **The record then certifies content nobody examined, and nothing reports it.**
        Drift-and-revert is harmless for the same reason the fence looked sufficient
        (same content, same blob); it is drift-and-STAY that lies, and it is invisible
        to a deriving implementation by construction rather than by oversight.

        Taking the observed blob as an input makes that case unrepresentable: a
        mismatch is a `skipped` entry with both ids, and there is nothing to fence
        because nothing was assumed.

        ⚠ MANDATORY, NOT OPTIONAL-WITH-A-FALLBACK. An `observed=None` that quietly
        derived would put the silent case back for every caller that forgot — the
        two-route shape §12-0-alpha exists to refuse, where the weaker route wins
        exactly when you least want it to.

        ⚠ `skipped` IS THE FAIL-CLOSED SURFACE. A caller handed eight paths and four
        subjects with no explanation records a narrower verdict than it believes it
        recorded, and coverage shrinking silently is what §12a exists to prevent.
        Every fenced path comes back with its reason and both blob ids.

        ⚠⚠ TIER 2, NOT TIER 3, AND §3's TABLE NOW SAYS SO. `write-tree` materialises
        the index into tree OBJECTS. That is a mutation of the object database by any
        honest reading — which is why the read allow-list refuses it and why this
        tool, not that list, is the right home for it. It is as small as a mutation
        gets: it touches no ref, no index and no working tree, it is idempotent for an
        unchanged index, and its output is unreachable garbage until something names
        it. Audited like every other Tier 2 call.
        """
        if not isinstance(observed, dict) or not observed:
            raise UsageError(
                "ledger_subjects(observed={path: blob_id_you_read}) — `observed` is "
                "required and must be non-empty. Hash each file WHEN YOU READ IT "
                "(record.module_evidence does exactly this) and pass what you saw. "
                "This tool verifies your reading against the index; it will not "
                "derive one for you, because a derived blob can name content you "
                "never examined.")
        for path, blob in observed.items():
            v = blob.strip() if isinstance(blob, str) else ""
            # ⚠ FULL-LENGTH, LOWERCASE HEX ONLY. An abbreviated id is the dangerous
            # input here, not a malformed one: it compares unequal to what `ls-files`
            # prints, so it would land in `skipped` reading "DRIFTED SINCE YOU READ
            # IT" — sending the caller to re-read a file that never moved. Refused at
            # the door with the reason, rather than mis-diagnosed downstream.
            if (not v or v != v.lower()
                    or any(c not in "0123456789abcdef" for c in v)
                    or len(v) not in (40, 64)):
                raise UsageError(
                    f"observed[{path!r}] must be a FULL git blob id (40 or 64 "
                    f"lowercase hex), got {blob!r}. Use `git hash-object -- <path>` "
                    f"when you READ the file, or column 3 of `git ls-tree -r <ref>`. "
                    f"An abbreviated id would be reported as drift against content "
                    f"that never moved.")

        basis, at_ref = self._basis_and_blobs(ref)

        subjects, skipped = [], []
        for path in sorted(observed):
            seen = observed[path].strip()
            # ⚠⚠ `lstrip("./")` STRIPS CHARACTERS, NOT A PREFIX, AND THAT WAS A LIVE
            # BUG. It turned `.claude/commands/x.md` into `claude/commands/x.md`, so
            # EVERY DOTFILE PATH was reported as "not a repo-relative path" — and the
            # unit fixtures never caught it because none of their paths began with a
            # dot. Found on the first call against the real repository, which is the
            # argument for making that call rather than trusting a green suite.
            rel = path.replace("\\", "/")
            if rel.startswith("./"):
                rel = rel[2:]
            if (rel.startswith("/") or ":" in rel or rel.startswith("../")
                    or "/../" in rel or rel in ("", "..", ".")):
                skipped.append({"path": path, "why": "not a repo-relative path; "
                                "`git ls-files` prints forward-slashed paths relative "
                                "to the repo root, and that is what a subject must "
                                "carry. Absolute paths and `..` traversal are refused"})
                continue
            actual = at_ref.get(rel)
            if actual is None:
                skipped.append({"path": rel, "observed": seen, "at_ref": None,
                                "why": f"not tracked at {ref} — an untracked file "
                                       f"cannot be a subject, because nothing will "
                                       f"ever be able to tell whether it changed"})
                continue
            if actual != seen:
                # ⭐⭐ THE CASE THE DERIVING IMPLEMENTATION CANNOT SEE.
                skipped.append({"path": rel, "observed": seen, "at_ref": actual,
                                "why": f"DRIFTED SINCE YOU READ IT: you examined "
                                       f"{seen[:12]}…, {ref} holds {actual[:12]}…. "
                                       f"Re-read this path and judge it again; a "
                                       f"verdict over the bytes you saw would name "
                                       f"bytes nobody examined"})
                continue
            subjects.append({"path": rel, "git_blob_id": actual})

        return self._receipt(
            "ledger_subjects", {"ref": ref, "paths": len(observed)}, "allowed",
            detail=f"{len(subjects)} subject(s), {len(skipped)} skipped at {ref}",
            extra={"basis": basis, "subjects": subjects, "skipped": skipped,
                   "ok": True})

    def _basis_and_blobs(self, ref: str):
        """The tree a record should name, and every blob under it.

        ⚠ `INDEX` is the case that matters and the one `write-tree` is needed for: a
        gate reviews what is STAGED, before the commit exists. `ledger_basis`'s own
        docstring calls it "the tree the commit will carry", and ZeroParadox verified
        2026-08-25 that a record made against the index tree SURVIVES the commit of
        that index — the ledger resolves a commit ref to its tree, so committing an
        unchanged index re-stales nothing.
        """
        if ref == "INDEX":
            res = self.git.run(["write-tree"], timeout=120)
            if not res.ok:
                raise RepoError(
                    f"git write-tree failed, so there is no tree to certify against: "
                    f"{res.output.strip()}. An unmerged index is the usual cause; "
                    f"resolve the conflict and stage it.")
            tree = res.stdout.strip()
            blobs = self._blobs(["ls-files"])
        else:
            res = self.git.run(["rev-parse", f"{ref}^{{tree}}"], timeout=60)
            if not res.ok:
                raise RepoError(f"cannot resolve {ref!r} to a tree: "
                                f"{res.output.strip()}")
            tree = res.stdout.strip()
            blobs = self._blobs(["ls-tree", "-r", ref])
        return ({"kind": "tree", "value": tree, "resolved_from": "explicit"}, blobs)

    # ⭐⭐ ASK GIT FOR THE FIELD BY NAME. This used to take the blob COLUMN as a
    # parameter, because `ls-files -s` and `ls-tree -r` put it in different places.
    # That was correct HERE — and the verdictLedger copy of the same parse took the
    # wrong one, returned the STAGE (`0`) for every staged file, and made every key at
    # that basis permanently unsatisfiable. `--format` deletes the field to count:
    # `%(objectname)` cannot accidentally be the stage.
    #
    # ⚠ STILL THE GIT BINARY, AND THAT IS A CHOICE. A native binding (libgit2) would
    # remove the parse too, and would REIMPLEMENT git in exchange. These ids are only
    # meaningful because they equal what `git add` actually wrote, filters included —
    # and filters are live in this repo (`.gitattributes` mandates LF for *.json; CRLF
    # moved `policy_sha` on 2026-08-25). A binding computing a filtered blob even
    # slightly differently would produce records that append cleanly and read STALE
    # for ever: the 2026-08-23 sha256 defect again, subtler and harder to find.
    _FMT = "--format=%(objectname)%x09%(path)"

    def _blobs(self, args) -> dict:
        """path -> blob id, from either command, in one shape."""
        res = self.git.run([*args, self._FMT], timeout=180)
        if not res.ok or not res.stdout.strip():
            raise RepoError(
                f"git {' '.join(args)} produced no file list: "
                f"{res.output.strip()[:200]}. `--format` needs git >= 2.38 "
                f"(ls-files) / 2.36 (ls-tree). An empty list is never served as an "
                f"empty repository — every path would silently fence as untracked.")
        out = {}
        for line in res.stdout.splitlines():
            if "\t" not in line:
                continue
            blob, path = line.split("\t", 1)
            out[path.strip()] = blob.strip()
        return out

    # -- the sanctioned escape from Tier 1 -------------------------------------

    def _reaper_policy(self) -> dict:
        """Harness-owned. Lives in THIS repo, not the gated party's, for the same reason the
        loop-break register does: the party whose worktrees are being reaped does not set the
        horizon."""
        path = Path(__file__).resolve().parents[1] / "config" / "worktree_reaper.v1.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            # ⚠ ABSENT CONFIG DISABLES THE REAPER, it does not default one. A built-in
            # horizon would be a second copy of the policy, and the direction it would be
            # wrong in is DELETION.
            return {}

    def _worktree_age_hours(self, path: Path) -> Optional[float]:
        """Newest touch on the worktree, in hours. None when it cannot be determined.

        ⚠ Windows does not bump a directory's mtime for an IN-PLACE file edit, so a tree
        someone is actively editing can look stale by this measure. That is why the two
        horizons matter rather than being a nicety: an actively-worked tree is DIRTY, and
        dirty gets seven days, not forty-eight hours. A CLEAN tree untouched for two days
        holds nothing to lose — its commits are in the shared object store either way.
        """
        stamps = []
        for candidate in (path, path / ".git"):
            try:
                stamps.append(candidate.stat().st_mtime)
            except OSError:
                pass
        if not stamps:
            return None
        return (time.time() - max(stamps)) / 3600.0

    @staticmethod
    def _porcelain_path(line: str) -> str:
        """The path out of one `git status --porcelain` line.

        ⛔⛔ `line[3:]` IS WRONG AND IT FAILED SILENTLY. Porcelain is `XY PATH` where X or Y
        may be a SPACE — an unstaged edit is " M f.txt". But `git.run` strips the whole output,
        which removes the leading space of THE FIRST LINE ONLY. So line 1 arrives as "M f.txt"
        and line 2 as " M g.txt", and a fixed slice is off by one for exactly one of them.
        Measured 2026-09-08: "f.txt" came back as ".txt".
        ⚠ AND THE DIRTINESS CHECK STILL SAID True, because ".txt" is non-empty — so the bug was
        invisible in every test that only asked IS it dirty. It surfaced the moment something
        asked WHICH PATH, which is the whole argument for naming rather than counting.
        ⚠ It also silently broke the `session_state` comparison: "ate_round.json" never equals
        "gate_round.json", so a declared session-state file could still count as work.
        """
        return line[2:].strip()

    def _worktree_dirty_paths(self, path: Path, session_state: list) -> Optional[list]:
        """The paths that make a worktree dirty, EXCLUDING declared session state.

        ⭐ Reported on every kept row so the `session_state` list cannot decay silently.
        ZeroParadox flagged it 2026-09-08: *"session_state is now a list someone maintains.
        The next runtime-rewritten tracked file that is not on it re-creates the defect for
        that one file, quietly."* Correct — and the answer is not a smarter list, it is making
        the omission SELF-ANNOUNCING. A chronically-dirty unlisted file appears in the same
        kept row on every hourly sweep, forever, which is a pattern a reader notices. A list
        that decays in silence is the defect; a list that decays in the output is a to-do.
        """
        res = self.git.run(["-C", str(path), "status", "--porcelain"], timeout=120)
        if not res.ok:
            return None
        ignore = set(session_state or [])
        out = []
        for line in (res.output or "").splitlines():
            entry = self._porcelain_path(line)
            if entry and entry not in ignore:
                out.append(entry)
        return out

    def _worktree_is_dirty(self, path: Path, session_state: list) -> Optional[bool]:
        """Dirty IGNORING session-state paths. None when git cannot answer.

        ⛔ `None` IS NOT `False`. A worktree whose status cannot be read is treated as
        dirty by the caller — absence of an answer must never render as "safe to delete".
        """
        res = self.git.run(["-C", str(path), "status", "--porcelain"], timeout=120)
        if not res.ok:
            return None
        ignore = set(session_state or [])
        for line in (res.output or "").splitlines():
            entry = self._porcelain_path(line)
            if entry and entry not in ignore:
                return True
        return False

    def _reap_worktrees(self) -> dict:
        """Remove worktrees nobody has touched inside their horizon.

        ⭐ It removes via `worktree(action='remove')` rather than deleting directly, so it
        INHERITS that path's refusals — the junction guard above is the reason. `git worktree
        remove` follows junctions and deletes what they point at while returning 0, measured
        2026-08-30. A reaper with its own delete would have to re-implement that guard, and
        the copy would be the one that goes stale.
        """
        policy = self._reaper_policy()
        if not policy:
            return self._receipt("worktree.reap", {}, "skipped",
                                 detail="no reaper policy configured; nothing was removed",
                                 extra={"removed": [], "kept": [], "configured": False})
        clean_h = float(policy.get("clean_after_hours") or 0) or None
        dirty_h = float(policy.get("dirty_after_hours") or 0) or None
        # ⚠ FROM `_SESSION_STATE`, NOT FROM THE POLICY FILE. The config used to carry its own
        # `session_state` list — a third declaration of the same fact, and the one furthest from
        # the guards that depend on it. The horizons stay in config because they are TUNABLE
        # POLICY the gated party must not set; membership is a STRUCTURAL FACT the guards read,
        # and splitting it across both is how the three got out of sync unnoticed.
        session_state = list(self._SESSION_STATE)
        main = Path(self.git.repo).resolve()

        removed, kept = [], []
        for raw in sorted(self._worktree_paths()):
            path = Path(raw)
            if path.resolve() == main:
                continue                      # ⛔ never the main checkout
            age = self._worktree_age_hours(path)
            dirty_paths = self._worktree_dirty_paths(path, session_state)
            dirty = None if dirty_paths is None else bool(dirty_paths)
            # ⚠ unreadable status counts as DIRTY — see `_worktree_is_dirty`
            treat_dirty = True if dirty is None else dirty
            horizon = dirty_h if treat_dirty else clean_h
            row = {"path": str(path), "age_hours": None if age is None else round(age, 1),
                   "dirty": dirty, "horizon_hours": horizon,
                   # ⭐ NAMED, not counted — a path that shows up here on every sweep for
                   # weeks is a session-state file missing from the policy, and saying which
                   # one is the difference between a decaying list and a visible to-do.
                   "dirty_paths": (dirty_paths or [])[:10]}
            if age is None or horizon is None or age < horizon:
                row["kept_because"] = ("age unknown" if age is None else
                                       "no horizon configured" if horizon is None else
                                       "inside its horizon")
                kept.append(row)
                continue
            try:
                self.worktree("remove", name=str(path))
                removed.append(row)
            except GitRobotError as exc:
                # ⭐ A REFUSED REMOVE IS REPORTED, NEVER FORCED. The junction guard exists
                # because forcing it destroyed a pinned Mathlib checkout once.
                row["kept_because"] = "remove refused: %s" % exc
                kept.append(row)
        return self._receipt(
            "worktree.reap", {"clean_after_hours": clean_h, "dirty_after_hours": dirty_h},
            "allowed",
            detail="reaped %d worktree(s), kept %d" % (len(removed), len(kept)),
            extra={"removed": removed, "kept": kept, "configured": True,
                   "session_state_ignored": list(session_state)})

    def worktree(self, action: str, *, ref: Optional[str] = None,
                 name: Optional[str] = None) -> dict:
        """Private throwaway checkouts — the alternative every Tier 1 refusal names.

        A worktree has its own HEAD, index and working tree, so anything done in
        one is unreachable from the caller's files. This is the one Tier 2
        operation gitRobot actively encourages, so it is one call.
        """
        if action == "list":
            return self.read("worktree", ["list"])
        if action == "add":
            ref = ref or "HEAD"
            if ref.startswith("-"):
                raise UsageError(f"{ref!r} is a flag, not a ref")
            self.scratch.mkdir(parents=True, exist_ok=True)
            safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in (name or ref))
            # ⚠⚠ UNIQUE PER PROVISION, NEVER DERIVED FROM THE REF. The name used to be
            # `<ref>-<hash of that same path>`, which is a pure function of the ref --
            # so two provisions at one ref COLLIDE BY CONSTRUCTION. Measured by
            # ZeroParadox 2026-08-25: an aborted `add` left `HEAD-7c335d652168` holding
            # a partial checkout, and every later `add` at HEAD hit
            # `fatal: '…' already exists` for ever.
            #
            # `mkdtemp` reserves the name ATOMICALLY, which is the property a
            # "does it exist yet?" probe cannot have: two concurrent rounds at one tree
            # is precisely the case the review-snapshot design would make routine, and
            # a check-then-create races exactly there.
            #
            # ⚠ It creates the directory, and git accepts adding into an EXISTING EMPTY
            # one -- verified 2026-08-25, exit 0. An empty directory and a partial
            # checkout are different things to git, which is the whole distinction the
            # old scheme lost.
            path = Path(tempfile.mkdtemp(prefix=f"{safe}-", dir=self.scratch))
            result = self.git.run(["worktree", "add", "--detach", str(path), ref],
                                  timeout=300)
            decision = "allowed" if result.ok else "failed"
            provisioned = (self._link_shared_deps(path) if result.ok else
                           {"linked": [], "copied": [], "not_provisioned": []})
            # ⭐ THE ARC OPENS HERE. Creating the worktree IS entering the arc, so the handshake
            # is sealed at the same moment — one place, the only place that makes worktrees.
            arc = self._seal_arc_state(path) if result.ok else {"sealed": False}
            return self._receipt("worktree.add", {"ref": ref, "path": str(path)}, decision,
                                 detail=result.output,
                                 extra={"path": str(path), "output": result.output,
                                        "ok": result.ok, **provisioned,
                                        "arc_state": arc,
                                        # ⭐⭐ RETURNED AT THE MOMENT OF USE, and it points at
                                        # `validate` rather than warning about the worktree.
                                        #
                                        # ⚠ AN EARLIER VERSION OF THIS FIELD WAS WRONG AND
                                        # WAS CALLED "ledger_writes_are_not_isolated". Tim,
                                        # 2026-09-06: "ledger changes from subtrees *should*
                                        # be supported — they have blob identifiers that make
                                        # them unique. The content is what matters, not its
                                        # location on disk." He is right, and the wrong
                                        # framing was worse than saying nothing: it presented
                                        # content-addressing — the property the whole ledger
                                        # rests on — as a hazard, which invites the next
                                        # reader to want location to matter.
                                        #
                                        # The real gap the probe record exposed is that the
                                        # server has a no-write dry run (`validate`) and the
                                        # only client cannot reach it, so a test of the
                                        # recording path had no choice but to append.
                                        "recording_here_is_real":
                                            "Verdicts are content-keyed on (step, path, "
                                            "git_blob_id), so recording from a worktree is "
                                            "SUPPORTED and binds to the content you looked "
                                            "at, not to where you stood. That also means "
                                            "there is no scratch ledger: to test whether a "
                                            "record is well-formed, call `validate` on the "
                                            "verdictLedger server — pure, no write, returns "
                                            "every V-rule violation at once.",
                                        # ⚠⚠ WHERE TO STAND, RETURNED WHEN IT MATTERS.
                                        # ZeroParadox 2026-09-05, healing by worktree: running
                                        # the worktree's checker with cwd still at the MAIN repo
                                        # produced a V16 refusal whose evidence path read
                                        # `../../../../../../../Workspace/ZeroParadox/tools/…`.
                                        # Setting ZPLEDGER_CONFIG did NOT fix it; setting cwd to
                                        # the worktree did.
                                        #
                                        # ⭐ Same silent-root defect that would have broken
                                        # `where.py` on its move: a tool resolving ROOT from its
                                        # INVOCATION context rather than its TARGET, failing in
                                        # a way that looks like a different problem. A traversal
                                        # path in an evidence field is the tell.
                                        #
                                        # ⚠ A fact returned when the worktree is created, not a
                                        # rule to remember — `add` handed back a path and said
                                        # nothing about where to stand.
                                        "run_tools_from": str(path),
                                        # ⛔⛔ "cd into this directory" WAS THIS FIELD'S WORDING
                                        # AND IT CAUSED THE FAILURE IT EXISTS TO PREVENT.
                                        # `CWD-1`, ZeroParadox 2026-09-20: a remediation agent
                                        # was briefed with this exact sentence, DID cd, and its
                                        # NEXT tool call built in the MAIN checkout — because a
                                        # shell's working directory does not survive a tool-call
                                        # boundary in that harness. Four PDFs went dirty in the
                                        # shared tree, two of which had been clean, and it
                                        # re-blocked a pending fast-forward for the second time
                                        # that day.
                                        #
                                        # ⚠⚠ THE ADVICE WAS NOT WRONG, IT WAS UNSURVIVABLE. `cd`
                                        # is state, and state set in one tool call is a bet on
                                        # an execution model the caller may not have. An
                                        # instruction that holds only while nothing intervenes
                                        # is a race, and it reads as obeyed right up until it
                                        # is not.
                                        #
                                        # ⭐ SO THE NOTE NAMES A PROPERTY OF EVERY COMMAND, NOT A
                                        # ONE-TIME ACT. Per-command is idempotent, survives any
                                        # boundary, and cannot be half-applied.
                                        #
                                        # ⚠ AND IT COLLIDES WITH THE CONSUMER'S `R-SHELL`, WHICH
                                        # SAYS "NEVER PREPEND cd" — true for the main checkout,
                                        # actively wrong for a worktree agent, and the two rules
                                        # met without either naming the other. Their filing is
                                        # right that this is a BRIEF-WORDING defect rather than
                                        # an agent error.
                                        "note": (
                                            "Run every command with its working directory set "
                                            "to this path — per command, not once. A bare `cd` "
                                            "does NOT survive a tool-call boundary in some "
                                            "harnesses (measured: CWD-1, 2026-09-20), and the "
                                            "next call silently lands in the MAIN checkout. "
                                            "Inline it: PowerShell `Set-Location <path>; <cmd>`, "
                                            "POSIX `(cd <path> && <cmd>)`, or pass cwd= if your "
                                            "runner takes one. "
                                            "A checker invoked with cwd elsewhere resolves ROOT "
                                            "to the wrong tree and records evidence paths full "
                                            "of '../..'; V16 is where that surfaces, and it "
                                            "reads as a config problem rather than a cwd one."
                                        )})
        if action == "reap":
            return self._reap_worktrees()
        if action == "prune":
            result = self.git.run(["worktree", "prune", "-v"], timeout=120)
            return self._receipt("worktree.prune", {}, "allowed" if result.ok else "failed",
                                 detail=result.output,
                                 extra={"output": result.output, "ok": result.ok})
        if action == "remove":
            if not name:
                raise UsageError("worktree(action='remove') requires name=<path from add>")
            path = Path(name)
            # Removable = anything GIT ITSELF lists as a worktree of this repo, except
            # the main checkout. Keying on git's own list rather than on gitRobot's
            # scratch directory means leftovers from other sessions can be cleaned up
            # (one was found stranded in a foreign scratchpad), while the set stays
            # enumerable from the repo instead of taken from the caller.
            known = self._worktree_paths()
            resolved = path.resolve()
            # ⚠⚠ REFUSE BEFORE GIT EVER SEES IT. `git worktree remove` FOLLOWS JUNCTIONS and
            # deletes what they point at, returning 0 — measured 2026-08-30, a junction to a
            # scratch target was removed along with the target while git reported success. The
            # documented procedure for healing pre-fix commits puts a junction to the pinned
            # Mathlib inside a worktree, so this is the live path to destroying it.
            #
            # ⚠ REFUSE RATHER THAN AUTO-CLEAN. Silently deleting something the caller created is
            # not this tool's shape, and a refusal that NAMES the junction teaches the hazard
            # where a quiet cleanup hides it. The escape is an action, not a flag.
            # ⚠⚠ REMOVE OUR OWN JUNCTIONS FIRST, THEN LET THE GUARD JUDGE WHAT IS LEFT. The
            # ones `worktree add` created are known and safely removable (rmdir on a junction
            # takes the link, never the target). Anything still present afterwards was made by
            # hand, and THAT is what the refusal below is for — a caller who linked something we
            # do not know about must clear it themselves, because we cannot know what it points
            # at. Before this, the guard refused the tool's OWN provisioning, which would have
            # made the sanctioned worktree flow un-teardownable.
            unlinked = self._unlink_shared_deps(resolved) if resolved.exists() else []
            if resolved.exists():
                links = _reparse_points_under(resolved)
                if links:
                    raise self._refuse(
                        "worktree.remove", {"name": name},
                        f"this worktree contains {len(links)} junction/symlink(s) — "
                        f"{', '.join(links[:5])}. `git worktree remove` FOLLOWS them and deletes "
                        f"what they point at, reporting success. If one targets the pinned "
                        f"Mathlib checkout, removing this worktree destroys it.",
                        "Remove each link FIRST, non-recursively, so only the link goes and not "
                        "its target — PowerShell: [System.IO.Directory]::Delete($p, $false). "
                        "Verify the target still exists, then remove the worktree. Note "
                        "os.path.islink() returns FALSE for a junction, so do not rely on it.", refusal_class="policy"
                    )
            if resolved == self.repo:
                raise self._refuse(
                    "worktree.remove", {"name": name},
                    "that is the main checkout, not a worktree.",
                    "The main checkout is not removable by design — it is the thing every "
                    "other guard here exists to protect.", refusal_class="policy"
                )
            if resolved not in known:
                # ⚠⚠ THE ORPHAN CASE, AND THE OLD REFUSAL NAMED TWO REMEDIES THAT BOTH
                # CANNOT WORK. Measured by ZeroParadox 2026-08-25: an aborted `add`
                # leaves a directory holding a partial checkout that git never
                # registered. `list` cannot show it -- git does not know it exists.
                # `prune` is the OPPOSITE case: it clears records whose directories are
                # gone, and here the directory is present and the record is not. So
                # every sanctioned route was closed while the refusal confidently named
                # two of them, and the only way out was a raw `Remove-Item` -- which is
                # a session with shell access working around this server, i.e. the
                # bypass §2 says a refusal without a workable alternative invents.
                #
                # ⚠ BOUNDED TO gitRobot'S OWN SCRATCH ROOT, which it created and which
                # holds nothing else. That is what makes a recursive delete safe to
                # offer here and nowhere else: outside it, a path git does not know is
                # somebody's actual work and the refusal below stands.
                scratch = self.scratch.resolve()
                orphan = (resolved != scratch and resolved.is_dir()
                          and scratch in resolved.parents)
                if orphan:
                    # Prune first: if git DID hold a stale record, this is the ordinary
                    # path and the rmtree below is then merely tidying the directory.
                    self.git.run(["worktree", "prune"], timeout=120)
                    shutil.rmtree(resolved, ignore_errors=False)
                    return self._receipt(
                        "worktree.remove_orphan", {"name": str(resolved)}, "allowed",
                        detail=f"removed an unregistered directory under {scratch}",
                        extra={"path": str(resolved), "orphan": True, "ok": True})
                raise self._refuse(
                    "worktree.remove", {"name": name},
                    f"{name!r} is not a worktree of this repository, and it is not a "
                    f"leftover directory under {self.scratch}.",
                    f"worktree(action='list') shows what git can remove. If the directory "
                    f"is gone but its record remains, worktree(action='prune') clears "
                    f"that. Neither applies to a path git never knew about outside "
                    f"gitRobot's own scratch root -- if that path is real work, removing "
                    f"it is not this server's call.",
                    refusal_class="policy" if resolved.exists() else "operational"
                )
            result = self.git.run(["worktree", "remove", "--force", str(path)], timeout=300)
            decision = "allowed" if result.ok else "failed"
            return self._receipt("worktree.remove", {"name": str(path), "unlinked": unlinked},
                                 decision,
                                 detail=result.output,
                                 extra={"output": result.output, "ok": result.ok,
                                        "unlinked": unlinked})
        raise UsageError(
            f"unknown worktree action {action!r}; expected add, list, remove or prune")

    def _worktree_paths(self) -> set:
        """Every path git reports as a worktree of this repo (main checkout included)."""
        result = self.git.run(["worktree", "list", "--porcelain"])
        out = set()
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                out.add(Path(line.split(" ", 1)[1].strip()).resolve())
        return out

    # =========================================================================
    # Explanation + history
    # =========================================================================

    def explain(self, refusal_id: str) -> dict:
        """Why an operation was refused and exactly what discharges it."""
        cached = self._refusals.get(refusal_id)
        if cached:
            return {"refusal_id": refusal_id, **cached}
        for record in self.audit.rows({"refusal_key": refusal_id}, reverse=True):
            detail = record.get("detail") or ""
            if detail.startswith(f"[{refusal_id}]"):
                return {"refusal_id": refusal_id, "op": record["op"],
                        "args": record["args"], "what": detail.split("] ", 1)[-1],
                        # Persisted with the refusal, so this survives a restart. It
                        # used to degrade to "the audit record is the durable copy",
                        # which was true and useless: the alternative is the half a
                        # caller actually needs, and losing it turns a refusal back
                        # into a dead end.
                        "alternative": record.get("alternative") or "(recorded before "
                        "alternatives were persisted; see 'what' above)",
                        "ts": record["ts"]}
        raise UsageError(f"no refusal with id {refusal_id!r} in this session or the log")

    # ⚠ The fields a reader actually scans after an incident. Everything else --
    # full args, gate verdicts, inventory payloads -- is behind `full=True`.
    SUMMARY_FIELDS = ("ts", "op", "decision", "head", "branch", "actor", "reason")

    def history(self, limit: int = 20, full: bool = False, op: Optional[str] = None,
                decision: Optional[str] = None) -> dict:
        """The append-only op log. SUMMARY BY DEFAULT.

        ⚠⚠ GRB-4. `limit=30` returned 194,296 characters across 818 lines -- it had
        to be dumped to a file and grepped. §7 gives this tool one job, answering
        "did this guard ever fire?" after an incident, and it could not be read at the
        moment it was needed. A tool that must be post-processed to be used has the
        wrong default.

        ⚠ The full record is one flag away, never gone: truncation that cannot be
        undone would trade an unreadable log for a lossy one.
        """
        where = {k: v for k, v in (("op", op), ("decision", decision)) if v}
        total = self.audit.count(where)
        # ⚠ The MOST RECENT `limit`, because an incident is always at the end. Fetched newest
        # first and turned back into log order, so only `limit` rows are ever parsed.
        if limit and limit > 0:
            shown = list(reversed(list(self.audit.rows(where, reverse=True, limit=limit))))
        else:
            shown = list(self.audit.rows(where))
        if not full:
            shown = [{k: r.get(k) for k in self.SUMMARY_FIELDS if r.get(k) is not None}
                     for r in shown]

        return {
            "count": len(shown), "total": total, "path": str(self.audit.path),
            "full": full,
            # ⚠ NAME WHAT WAS LEFT OUT. A window that renders like the whole log is
            # the defect this file fixes elsewhere; silence about 780 skipped rows
            # would be that same shape.
            "omitted": max(0, total - len(shown)),
            "note": (None if len(shown) == total else
                     f"showing the most recent {len(shown)} of {total} \u2014 raise limit, "
                     f"or filter with op=/decision="),
            "records": shown,
        }

    def admission(self, action: str = "push") -> dict:
        """JUST the admission set for `action` — the one field callers actually wanted.

        MEASURED 2026-09-08, and this is the whole reason it exists. `requirements()` returns
        11,904 bytes for `push`, of which `exclusion_rationale` is 9,463 (79%) and `admitted`
        is 303 (2.5%). The consumer, asked what it was after across ~99 calls, answered: "ONE
        FIELD, EVERY TIME: `admitted`. Nothing else in that payload was ever read by me."
        A 39x overhead on the only field anybody wanted, and `requirements` takes no parameter
        but `action`, so there was no way to ask for less.

        AND IT IS WHY THE CHEAP TOOLS WENT UNUSED. verdictLedger's `progress` and
        `coverage_gap` REFUSE without an admission set — correctly; "nobody said" and "nothing
        gates this" must stay different answers. But that made a 3.9 KB tool cost 3.9 KB plus
        an 11.9 KB prerequisite, while `inventory` answers ungated at 57.9 KB. An agent that
        just wants an answer takes the tool that does not refuse. Measured over one night:
        `progress` 6 calls, `inventory` and `status` 60 between them for 6.3 MB.

        A cheap tool with a mandatory expensive prerequisite is not a cheap tool. This makes
        the prerequisite cheap so the routing advice can actually be followed.

        A NAMED TOOL RATHER THAN A FLAG ON `requirements`, deliberately. Under deferred tool
        loading an agent picks from bare names and descriptions and has no schema, so a
        parameter is invisible until it spends a load. That was measured too: an outside
        auditor received ~200 tool names with no schemas and found the routing map on
        `requirements` BY ACCIDENT.
        """
        full = self.requirements(action)
        return {
            "action": action,
            "admitted": full.get("admitted") or [],
            "count": len(full.get("admitted") or []),
            "registered_not_admitted": full.get("registered_not_admitted") or [],
            # A pointer, not a copy. The rationale is 9 KB and belongs where it already is.
            "full_detail": ("requirements(action=%r) carries the exclusion rationale, the "
                            "preconditions, the order of operations and which_tool_answers_what"
                            % action),
        }

    def requirements(self, action: str = "push") -> dict:
        """⭐⭐ THE SUCCESS CONDITIONS FOR `action`, SERVED FROM THE CONFIG THAT ACTUALLY GATES.

        Tim, 2026-08-30: *"it might be worthwhile having a specific endpoint to call that
        documents the exact success conditions for things to work.. that way whenever a chronic
        mistake like that is made, it will have the 'this is what you need to do to fix it'
        directly in front at the right moment."*

        ⚠⚠ IT EXISTS BECAUSE gitRobot SERVED ITS ADMISSION SET NOWHERE, AND THAT CAUSED A
        MEASURED DEFECT. 2026-08-30: ZeroParadox reported `heal_plan` for dropping a failing
        gating step (`rely`). It had not — `rely` is REGISTERED but deliberately NOT ADMITTED,
        and the only queryable list was the ledger's REGISTRY, which is a superset. With no way
        to ask what actually gates, a caller derives a set, and then two internally-consistent
        systems disagree about what "complete" means. **Registered means RECORDABLE; admitted
        means REQUIRED.** That distinction had a home in a contract document nobody is obliged
        to open, and none on the tool surface where the mistake gets made.

        ⚠ EVERY FIELD IS DERIVED FROM LIVE CONFIG, NOT WRITTEN HERE. The admitted list comes
        from the same `admission.v1.json` that `_require_inventory` reads, and the exclusion
        reasons are quoted out of that file's own `_`-prefixed keys. A hand-maintained copy of
        the success conditions would be the second copy this project keeps removing — and it
        would be the most convincing kind, because it would read as authoritative.
        """
        # ⚠⚠ THE LIST COMES FROM `admission_for`, NOT FROM THE RAW DOCUMENT, AND THE FIRST
        # VERSION OF THIS GOT IT WRONG. Reading `doc["admission"][action]` directly returned []
        # for an unknown action, so `requirements("shove")` reported "0 admitted" — an unnamed
        # action rendering as unrestricted, which is the precise failure `admission_for`
        # validates against and which this tool exists to make legible. Caught by its own test.
        # `admission_doc` is used ONLY for the rationale prose below.
        admitted = sorted(ledger_client.admission_for(action))
        doc = ledger_client.admission_doc()
        # ⚠⚠ THE FIRST VERSION CALLED A FUNCTION THAT DOES NOT EXIST AND SWALLOWED THE
        # AttributeError, so `registered_not_admitted` came back `[]` — reading as "nothing is
        # excluded" when it meant "I could not look". That is a fail-open rendering as a clean
        # result, in the field this tool was BUILT to surface: the whole point is naming `rely`.
        # Caught by running it against the live repo rather than by the tests, which never
        # asserted the list was non-empty. A bare `except` around the load-bearing lookup was
        # the actual defect; the wrong name was just what triggered it.
        registry, registry_error = [], None
        try:
            registry = sorted((ledger_client.call("requirements", {}) or {}).get("types") or [])
        except Exception as exc:                       # noqa: BLE001 - reported, never hidden
            registry_error = f"{type(exc).__name__}: {exc}"
        not_admitted = sorted(set(registry) - set(admitted))
        # the file's own words for why something was excluded — never a paraphrase
        rationale = {k: v for k, v in doc.items()
                     if k.startswith("_") and isinstance(v, str)}
        return {
            "action": action,
            "admitted": admitted,
            "admitted_count": len(admitted),
            "registered_not_admitted": not_admitted,
            # ⚠ AN EMPTY LIST AND AN UNREADABLE REGISTRY MUST NOT LOOK THE SAME. If the lookup
            # failed, say so here rather than letting `[]` read as "nothing excluded".
            "registry_unreadable": registry_error,
            "_registered_vs_admitted": (
                "REGISTERED means a verdict of that type may be RECORDED. ADMITTED means it "
                "must be GREEN for this action. The registry is deliberately larger. A step in "
                "`registered_not_admitted` failing does NOT block this action — see the "
                "rationale below before spending rounds on it."),
            "exclusion_rationale": rationale,
            "preconditions": [
                "a `reason` on every mutating call — it is the only durable record of why",
                "a clean tree for anything that moves a branch (untracked files count as dirty)",
                "for push: EVERY commit in the range carries its own admission set, not just "
                "the tip — can_push walks them all",
                "no force, no lease, no --no-verify: no parameter reaches them, so the "
                "pre-push hook always runs as the backstop",
            ],
            "order_of_operations": [
                "1. heal_plan(action, ref, admission) — ask what is owed",
                "2. FIX everything in `blocked` first. Those are FAILED, not stale; re-running "
                "finds the same finding, and recording before the fix buys keys that die on "
                "the next commit",
                "3. THEN re-run everything in `auto` and record (mechanical, no judgement)",
                "4. `agent` needs a review round — an agent and a judgement, never automated",
                "5. push(branch, reason) — returns a run_id; poll push_status()",
            ],
            "which_tool_answers_what": {
                "may this action proceed?": "verdictLedger inventory(action, ref, admission) -> complete",
                "may this RANGE be pushed?": "verdictLedger can_push(rev_range, admission, commit_admission)",
                "what do I need to re-run?": "verdictLedger heal_plan(action, ref, admission)",
                "which PATHS does step X owe?": "verdictLedger coverage_gap(step=X)",
                "is it converging?": "verdictLedger progress(action, ref, admission)",
                # ⛔ ADDED 2026-09-08 AFTER THE MAP CONTRADICTED THE SERVER. `admission()`
                # shipped at 20:28 and this map still answered its question with
                # `requirements` — so the START HERE line and the routing map, two surfaces
                # a cold agent reads minutes apart, gave different answers to the same
                # question. The consumer caught it on the first read-through.
                "what gates this action?": ("gitRobot admission(action) — 665 bytes, JUST the "
                                            "set. This call adds the rationale and the map."),
                "what must be GREEN, cheaply?": "gitRobot admission(action)",
                "why was I refused?": "gitRobot explain(refusal_id)",
            },
            "source": "gitRobot/config/admission.v1.json (the file _require_inventory reads)",
        }


def _reparse_points_under(root: Path, limit: int = 20) -> list:
    """Every junction / symlink / reparse point inside `root`, as relative paths.

    ⭐⭐ MEASURED 2026-08-30, AND THE RESULT IS THE REASON THIS EXISTS:

        git worktree add --detach wt HEAD     rc=0
        mklink /J wt/.lake -> REAL/           rc=0
        git worktree remove --force wt        rc=0     <- reports SUCCESS
        PRECIOUS SURVIVED:                    False    <- the target was DELETED

    **`shutil.rmtree` does not follow junctions; `git worktree remove` DOES.** So the safety
    argument that covers gitRobot's ORPHAN path does not cover its REGISTERED path, which shells
    out to git — a control whose reasoning is about a different code path than the one that runs.

    ⚠ THIS IS NOT HYPOTHETICAL. Healing pre-fix commits requires checking each one out in a
    worktree and running the checkers there, and a fresh worktree has no `.lake`, so `check_paths`
    withholds. The documented remedy is a directory junction to the main checkout's `.lake` —
    which points at the pinned Mathlib. Removing that worktree through git deletes it.

    ⚠⚠ `os.path.islink()` RETURNS FALSE FOR A JUNCTION (Python 3.12.10, measured), so the obvious
    guard does not fire. Detection is the REPARSE POINT attribute, which is the thing junctions
    and symlinks actually share.
    """
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        for name in list(dirnames) + list(filenames):
            full = Path(dirpath) / name
            try:
                attrs = getattr(full.lstat(), "st_file_attributes", 0)
            except OSError:
                continue
            if attrs & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                found.append(str(full.relative_to(root)))
                if len(found) >= limit:
                    return found
        # ⚠ DO NOT DESCEND INTO ONE WHILE LOOKING FOR THEM. Walking into a junction would
        # enumerate the target — here that is the whole of Mathlib, and it would also report
        # its contents as if they lived in the worktree.
        dirnames[:] = [d for d in dirnames
                       if not (getattr((Path(dirpath) / d).lstat(), "st_file_attributes", 0)
                               & getattr(_stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))]
    return found
