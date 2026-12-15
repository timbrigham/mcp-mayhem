"""FastMCP server exposing gitRobot over streamable HTTP.

Run:
    GITROBOT_REPO=C:\\Workspace\\ZeroParadox python -m gitrobot_server.server
    # optional: GITROBOT_DATA, GITROBOT_HOST (default 127.0.0.1),
    #           GITROBOT_PORT (default 8010), GITROBOT_ACTOR (default "mcp")

⚠ THE MODULE PATH ``gitrobot_server`` IS LOAD-BEARING — never ``mcp_server``.
The process supervisor identifies a running server by process name plus a
command-line substring, with no working-directory or port filter. The sibling
registry already runs ``python -m mcp_server.server``; a second server on that
module path would be indistinguishable from it, and a gitRobot repair would have
targeted and killed the registry instead.

⚠ It enforces nothing itself. Every tool call delegates to ``core``, which owns
tier classification, the gate pipeline, git invocation and the audit log. If this
server is down the rules still exist and ``python -m core.cli`` still applies
them — the availability cost is that agent git is unavailable, which is why Tier 3
reads depend on nothing but a subprocess call.

Absent by design, and asserted absent by a test: no force, no no_verify, no
skip_gates, no allow_dirty, no repo, no raw passthrough. A control nobody has
seen fail is a hypothesis.
"""

from __future__ import annotations

import os
import time
import functools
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

from gitrobot_server.results import (  # noqa: E402
    ExplainResult, HistoryResult, PreflightStatusResult, PushStatusResult,
    AdmissionResult, AttestResult, ReadResult, ReceiptResult, RequirementsResult, StatusResult,
    VocabularyResult)

from core import callctx
from core import calls
from core.engine import GitRobot
from core.errors import GitRobotError, RefusalError, UsageError

REPO = os.environ.get("GITROBOT_REPO", r"C:\Workspace\ZeroParadox")
DATA = os.environ.get("GITROBOT_DATA", "data/git_ops.jsonl")
ACTOR = os.environ.get("GITROBOT_ACTOR", "mcp")

mcp = FastMCP(
    "gitRobot",
    instructions="""Mediated git for one fixed repository. Its value is what it REFUSES:
history-rewriting and working-tree-destroying operations are not exposed, because an agent
that can reset --hard can destroy uncommitted work and then correctly report the tree clean.

START HERE: admission(action='push') - ~665 bytes, and it is what verdictLedger's progress(),
coverage_gap() and can_push() refuse without. Then requirements(action='push') ONCE if you
want the which_tool_answers_what routing map and the exclusion rationale: it is ~12KB and 79%
of that is prose you probably do not need twice. status() is comprehensive and LARGE (~57KB
of embedded inventory) - prefer read(op='status', args=['--short']) for the everyday answer.

THE FIVE THAT MATTER: requirements - read - status - commit - worktree.

THE MISTAKE THAT WILL BITE YOU: reaching for a destructive verb and reading the refusal as a
dead end. Every refusal names the sanctioned alternative, and it is almost always
worktree(action='add') - a private detached checkout where nothing you do can reach the
caller's files. Recording a verdict from inside one is SUPPORTED and correct.

⛔⛔ BUT "SUPPORTED" IS A CLAIM ABOUT THIS SERVER, NOT ABOUT YOUR CHECKER'S ANSWER, and that
sentence has now cost a wasted heal twice. A worktree is a DIFFERENT UNIVERSE: it does not
carry gitignored or nested content the main checkout has, so a checker that enumerates the
tree sees FEWER files there and can report a shortfall as success. Measured by the consumer
2026-09-25 (their HEALWT-1, class DC-63): healing a stale step from a worktree recorded 418
subjects where 419 were needed, exit 0, receipt "recorded PASS", and the step stayed STALE.
First instance was 2026-09-21, a checker exiting 0 in a worktree where the main checkout
exits 1. ⚠ gitRobot cannot detect this - the universe a checker enumerates is the checker's
business. So: recording from a worktree is permitted and audited; whether the COUNT is
complete is yours to verify, and a subject count lower than the main checkout's is the
signature.

⚠ A WORKTREE IS NOT REQUIRED FOR ORDINARY WORK, and this block used to imply it was by
promoting it everywhere and never saying the opposite. Committing content on the MAIN
checkout is allowed, normal, and the plurality of what happens here: measured 2026-09-23
over the full audit, 225 commits on main against 83 in worktrees, and NO commit has ever
been refused for not using one - all 29 refusals were the pre-commit gate or gate_round.json.
Use a worktree when a refusal names it, or when you need concurrency; not because you think
the main tree is off-limits. If you changed files on main and they went through, that is the
system working, not a gap in it.

A worktree from add is DETACHED, so it has no branch name. Carry its commit SHA back:
merge(branch=<the sha>, reason=...) accepts any commit-ish, despite that parameter being
called 'branch'.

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
    host=os.environ.get("GITROBOT_HOST", "127.0.0.1"),
    port=int(os.environ.get("GITROBOT_PORT", "8010")),
)

# ⚠ AFTER the constructor: FastMCP registers its own call_tool handler there, and this
# replaces it so a refusal sets `isError` while the body stays pure JSON.
_install_is_error(mcp)
# Resources get the same classification the tool path has had since the ledger was
# built: a failure says whether retrying could ever help. Found missing 2026-09-08.
install_resource_classification(mcp)


def _robot() -> GitRobot:
    # Fresh per call so it always reflects the tree as it is now.
    return GitRobot(REPO, data_path=DATA, actor=ACTOR)


def _session_id():
    """The MCP session id of the request being served, or None when there is none (stdio, or
    called outside a request)."""
    # Attribution must never break a call, so any failure here records null rather than raise.
    try:
        request = mcp.get_context().request_context.request
        headers = getattr(request, "headers", None)
        return headers.get("mcp-session-id") if headers is not None else None
    except Exception:
        return None


def _client_info() -> tuple:
    """(name, version) the MCP client reported in its initialize handshake, or (None, None).
    Self-reported by the client; recorded as given."""
    try:
        info = mcp.get_context().request_context.session.client_params.clientInfo
        return (info.name, info.version)
    except Exception:
        return (None, None)


async def _guard(tool: str, *args, **kwargs) -> dict:
    """Run the operation OFF the event loop, and turn every failure into a result.

    ⚠ The offload is not an optimisation. FastMCP calls a synchronous tool
    function directly on the event loop (`func_metadata.call_fn_with_arg_validation`
    ends in a bare `return fn(...)`), so any blocking work here stalls the whole
    uvicorn server — including the health endpoint the process supervisor polls
    every 30s. Measured 2026-08-22: a ~155s gate run made the supervisor declare
    gitRobot Down and restart it, killing the run mid-flight and losing both the
    verdict and its audit trail. Every tool is therefore async and every
    operation runs on a worker thread; the loop stays free to answer probes.
    """
    # Attribution for the audit rows this call writes (core/callctx.py). Set here, on the event
    # loop inside the request, and carried into the worker thread by anyio's context copy.
    # `tool` is the registered tool's name and the GitRobot method it runs; the two are the same
    # by construction (tests/test_tool_calls_log.py). A robot that cannot be built (the repository
    # is missing) still writes its call row.
    call = _client_call_id()
    callctx.set_caller("mcp", _session_id(), _client_info(), call[0])
    # One row per call, reads included, naming the client's own call id (core/calls.py). Written
    # on every exit path, an unexpected exception included, so a call never goes unrecorded.
    try:
        robot = _robot()
    except BaseException as exc:
        # Not caught into a result: a robot that cannot be built raised out of the tool before
        # this log existed, and the log must not change what the caller receives.
        _log_call(tool, call, "raised", getattr(exc, "error_type", None),
                  exception=type(exc).__name__)
        raise
    try:
        fn = getattr(robot, tool)
        out = {"ok": True, **await anyio.to_thread.run_sync(
            functools.partial(fn, *args, **kwargs))}
        _log_call(tool, call, "returned")
        return out
    except RefusalError as exc:
        _log_call(tool, call, "refused", exc.error_type, exc.refusal_id)
        return {"ok": False, "error_type": "refusal", "error": str(exc),
                "alternative": exc.alternative, "refusal_id": exc.refusal_id}
    except GitRobotError as exc:
        _log_call(tool, call, "error", exc.error_type)
        return {"ok": False, "error_type": exc.error_type, "error": str(exc)}
    except BaseException as exc:
        _log_call(tool, call, "raised", exception=type(exc).__name__)
        raise


def _client_call_id() -> tuple:
    """(the client's per-call id or None, its state) from the request's `_meta` (core/calls.py).
    Outside a request there is no `_meta`: absent."""
    try:
        meta = mcp.get_context().request_context.meta
    except Exception:
        return None, "absent"
    return calls.client_call_id(meta)


def _log_call(tool, call, outcome, error_type=None, refusal_id=None, *,
              exception=None) -> None:
    """Logging only: a failure to write the row is reported on stderr and never changes the
    call's result, the same footing the HTTP call log has."""
    try:
        calls.append(calls.path_beside(DATA), tool=tool, call_id=call[0],
                     call_id_state=call[1], outcome=outcome, error_type=error_type,
                     refusal_id=refusal_id, exception=exception)
    except Exception as exc:
        try:
            print(f"gitRobot: tool_calls row not written for {tool}: {exc!r}", file=sys.stderr)
        except Exception:
            pass        # stderr itself is gone (a broken pipe): the call's result still stands


# -- Tier 3: reads ------------------------------------------------------------

@mcp.tool(title='Read a file at a ref',
          annotations=ToolAnnotations(title='Read a file at a ref', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def read(op: str, args: Optional[list[str]] = None, repo_mode: str = "main",
               worktree: Optional[str] = None) -> ReadResult:
    """Run an allow-listed READ-ONLY git command. No gate, no audit, always available.

    Pass the subcommand and its arguments separately: read(op='log', args=['-5','--oneline']).
    Available: status, log, diff, show, ls-files, ls-remote, rev-parse, rev-list, cat-file,
    describe, blame, shortlog, and the read forms of config/branch/remote/worktree/stash/tag.

    Anything not on the list is REFUSED rather than passed through — that is what makes
    "not yet classified" safe by default. If you need a MUTATION use the dedicated tool.
    `repo_mode` is 'main' or '.claude-local' (a named nested repo). There is no repo path
    parameter: gitRobot acts on exactly one repository, fixed at startup.

    `worktree=<path>` reads a REGISTERED worktree instead of the main checkout — the same
    target `stage`, `unstage` and `commit` take, validated against the registered set. Use it
    to inspect the tree you are working in: an agent that can WRITE to a worktree but cannot
    READ it is pushed toward raw git, which is the one outcome this surface exists to prevent."""
    return await _guard("read", op, args, repo_mode=repo_mode, worktree=worktree)


@mcp.tool(title='Repository and gate status',
          annotations=ToolAnnotations(title='Repository and gate status', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def status() -> StatusResult:
    """Tree state, branch, unpushed commit count, what would block a push, and whether a
    preflight or push is still running.

    `would_block_push` is TIP-SCOPED and cheap. It answers "would a push of THIS COMMIT be
    refused" — it does NOT walk the range, and a push publishes a range. When more than one
    commit is unpushed, `range_question` carries the exact `can_push` call that does answer it.

    ⚠ Read `would_block_push: []` as "the tip is clear", never as "the push will go". Measured
    2026-09-05: a caller healed the single item this named, ran a 27-minute preflight, got it
    green, and was refused on eleven intermediate commits this field had never mentioned.

    ⭐⭐ `in_flight` IS THE CHECK-IN: *is my job still running, or is it wedged?* One row per
    long-running operation, each carrying `state`, `elapsed_seconds`, and a computed `stuck`.
    The rows are DELEGATED from `preflight_status()` / `push_status()` and summarised — the
    gate transcripts stay there, and `detail_via` on each row names the tool that has them.

    ⛔ `stuck` IS NARROW ON PURPOSE: true only when the run has recorded NO terminal row AND
    its elapsed time has passed the cap that actually bounds it. So `stuck: false` covers a
    concluded run, a run inside its budget, AND a run whose age could not be read — `state` is
    what says which, and `note` marks the third. Measured twice (2026-09-02, 2026-09-21): the
    same reader concluded a LIVE preflight was dead by enumerating processes that could never
    have shown it, the second time four minutes before it finished normally. A field that
    cried wedged early would have confirmed that wrong answer in an authoritative voice.

    ⚠⚠ THE TWO CAPS DIFFER BY A FACTOR OF TWO AND THE ROW SAYS WHICH IT USED. A preflight is
    bounded by the pre-push GATE PHASE (1800s). A push is bounded by the whole `git push`
    subprocess — hook AND network — at 3600s. `cap_seconds` and `cap_prices` travel together
    so an elapsed time is never compared against the wrong ceiling."""
    return await _guard("status")


# -- Tier 2: mediated mutations -----------------------------------------------

@mcp.tool(title='Stage paths',
          annotations=ToolAnnotations(title='Stage paths', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def stage(paths: list[str], repo_mode: str = "main",
                worktree: Optional[str] = None) -> ReceiptResult:
    """Stage NAMED paths. There is no bulk form on the main repository.

    `-A`/`.`/`-u` are refused there because background agents write to this checkout
    concurrently, so a bulk add stages files this session never touched — a scratch probe
    reached permanent history exactly that way. List what you changed; read(op='status')
    shows the candidates. `.claude-local` is exempt (bulk add is its documented flow):
    stage(paths=['-A'], repo_mode='.claude-local')."""
    return await _guard("stage", paths, repo_mode=repo_mode, worktree=worktree)


@mcp.tool(title='Unstage paths',
          annotations=ToolAnnotations(title='Unstage paths', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def unstage(paths: list[str], reason: Optional[str] = None,
                  repo_mode: str = "main", worktree: Optional[str] = None) -> ReceiptResult:
    """Remove NAMED paths from the index. The WORKING TREE IS UNTOUCHED.

    The inverse of , and it exists because on this pipeline staging is a
    VERIFICATION step rather than a statement of commit intent: checkers record against
    the STAGED content, so a file must be staged to be verified — and until now there
    was no way back out. A session that verified more than it was ready to commit had
    an index it could not narrow.

    This is NOT in the Tier 1 class with reset --hard, checkout -- . and clean. Those
    are refused because they destroy uncommitted WORKING-TREE state that exists nowhere
    else. This cannot touch the working tree at all; it clears index entries and the
    files on disk are exactly as they were. What it can discard is a staged
    INTERMEDIATE that differs from the worktree — a way-point, not the work.

    Named paths only, no bulk form: background agents write to this checkout
    concurrently, so 'unstage everything' would clear entries this session never made."""
    return await _guard("unstage", paths, reason=reason, repo_mode=repo_mode,
                        worktree=worktree)


@mcp.tool(title='Commit staged work',
          annotations=ToolAnnotations(title='Commit staged work', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def commit(message_file: str, reason: Optional[str] = None,
           repo_mode: str = "main", worktree: Optional[str] = None) -> ReceiptResult:
    """Commit the staged index. The message is read from a FILE, never passed as an argument.

    Prose contains newlines, quotes and non-ASCII; every one of those is a quoting hazard on
    the way to a subprocess, and a file has no such edge. Write the message with the Write
    tool, then pass its path.

    The project's pre-commit pipeline runs FIRST, so a failing gate costs you a report rather
    than a half-made commit; the installed hook then runs again during the commit as the
    backstop. There is no way to skip either — gitRobot never passes --no-verify and no
    parameter here reaches it.

    ⭐ `worktree=<path>` COMMITS FROM A WORKTREE instead of the main checkout — the basis of
    concurrent editing, since a worktree has its own HEAD, index and working tree. The path must
    be one `git worktree list` reports for this repository; anything else is refused, because the
    caller does not get to invent a path. Get one from worktree(action='add'), which also links
    the shared `.lake` so the tree can actually build.

    ⚠ THE GATE RUNS IN THE TREE BEING COMMITTED, not the main one. A worktree whose pipeline
    fails is refused even if the main checkout would pass — verifying one tree while committing
    another is exactly the mistake this project keeps finding."""
    return await _guard("commit", message_file, reason=reason, repo_mode=repo_mode,
                        worktree=worktree)


@mcp.tool(title='Run the push preflight',
          annotations=ToolAnnotations(title='Run the push preflight', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def preflight(reason: Optional[str] = None) -> ReceiptResult:
    """START the full pre-push pipeline WITHOUT pushing. Returns IMMEDIATELY.

    ⚠⚠ A PREVIEW, NOT A PRECONDITION. push does NOT require it and never asks whether one ran:
    the only thing push demands is the verdictLedger inventory for the exact HEAD. This
    docstring claimed the opposite until 2026-09-16 — see push() — and a caller had built on it.
    Run it to learn what the hook will say while you can still act on it. A gate that runs inside the push has a
    zero-length response window: the push completes in the same invocation, so the findings
    arrive after the irreversible act. This splits the verdict from the act.

    ⚠⚠ It does NOT wait. The pipeline takes ~155s on the real repo, which outlives both the
    call window and the process supervisor's 30s health poll — held open, it gets the server
    killed mid-run. So this returns a run_id straight away and the pipeline continues in the
    background; poll `preflight_status()` for the verdict.

    ⚠ A verdict is bound to the HEAD it ran against, so committing again makes it describe a
    tree you are no longer pushing. It is judged over the refs that HEAD would push (gitRobot
    feeds your hook git's own `<local ref> <local sha> <remote ref> <remote sha>` line since
    2026-09-16); the receipt carries `push_refs` and `range` so you can see WHAT was judged.
    ⛔ Before that fix it fed the hook nothing, so a hook deriving scope from those refs judged
    an EMPTY scope and reported clean — measured on a real push that then failed over 76
    files."""
    return await _guard("preflight", reason=reason)


@mcp.tool(title='Preflight state',
          annotations=ToolAnnotations(title='Preflight state', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def preflight_status() -> PreflightStatusResult:
    """The state of the latest preflight for the current HEAD.

    ⚠ It is a PREVIEW's state: `passed` does not authorise a push and push never reads it. The
    gate is the verdictLedger inventory — see push().

    'running' / 'passed' / 'failed' / 'died' / 'none'. 'died' means a run was interrupted
    (its process is gone) and never recorded a verdict — worth having as its own state,
    because "it failed" and "it never ran" are different facts and only one of them means
    the gate actually judged your tree."""
    return await _guard("preflight_status")


@mcp.tool(title='Push to the remote',
          annotations=ToolAnnotations(title='Push to the remote', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def push(branch: str, reason: str, repo_mode: str = "main") -> ReceiptResult:
    """Push a branch. On the main repo: requires the verdictLedger INVENTORY for the CURRENT
    HEAD to be satisfied, checked synchronously before the run starts.

    ⛔⛔ preflight() IS A PREVIEW, NOT A PRECONDITION, and this line said the opposite until
    2026-09-16. ZeroParadox read it as the contract — which it is, being the only surface a
    caller can see — and let a push run believing a passing preflight receipt was discharging a
    stated requirement. The rule it taught is the failure this server removed: preflight stored
    ONE BIT, and on 2026-08-23 that bit said pass while the ledger said 0/19. When two
    mechanisms answer one question the weaker one is what lets things through, so the bit was
    deleted and the ledger is the only authority gitRobot consults.

    repo_mode='.claude-local' pushes that nested repository to its OWN remote instead. It is a
    genuinely separate repo with its own history and no gate pipeline, so no inventory is
    required there — demanding a verdict from a pipeline that does not exist would make the
    operation permanently unreachable rather than safe. Reason and audit still apply.

    Since 2026-12-15 a '.claude-local' push FETCHES FIRST, and when origin/<branch> has commits
    the local branch lacks (a scheduled cloud job commits there daily) it MERGES them in (--no-ff)
    before pushing; the receipt's `integrated` names the count, the incoming paths and the merge
    commit. It refuses instead, changing nothing, when the fetch fails, <branch> is not checked
    out, anything is staged, an incoming path has uncommitted work here, or the merge conflicts.
    Main-repo pushes never do this.

    RETURNS IMMEDIATELY WITH A run_id — POLL push_status(). The pre-push hook re-runs the full
    pipeline as the backstop, and that outlives the client's 300s call window. Held open, the call
    is abandoned mid-push and the audit records nothing. Same split preflight() has had since
    2026-08-22, for the same reason.

    ⛔ HOW LONG IS A PROPERTY OF THE RANGE, NOT A CONSTANT, and this line served a flat
    twenty-five-minute figure until 2026-09-17. That figure was real — ONE run, 1498s, on 2026-08-30 — promoted to a present-tense
    claim about the pipeline, and by 2026-09-17 it was 2.1x the median. Measured over the 47 runs
    recorded in the audit log: median 672s, min 26s, max 1800s (the budget, so a timeout). A
    two-file push and a 29-commit arc are not the same wait. ⚠ Ask a receipt, not a docstring:
    every run's real duration is the gap between its `started` row and its terminal row. The installed pre-push hook runs
    on every push as the backstop, with git's own refs — there is no --no-verify on this
    surface.

    Every REFUSAL is still immediate and synchronous — branch shape, missing reason, and the
    ledger inventory. Only the irreversible act is backgrounded, so "not allowed" always comes
    back from the call you made.

    No force, no lease, no upstream override, no --no-verify: no parameter here reaches any of
    them, so the installed pre-push hook runs as the backstop on every push. private/* branches
    are refused outright. The reason is recorded in the audit log, which is the only durable
    record of why a publication happened."""
    return await _guard("push", branch, reason=reason, repo_mode=repo_mode,
                        wait=False)


@mcp.tool(title='The admission set, and nothing else',
          annotations=ToolAnnotations(title='The admission set, and nothing else', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def admission(action: str = "push") -> AdmissionResult:
    """THE ADMISSION SET ALONE — the steps that must be GREEN for `action`. ~665 bytes.

    CALL THIS BEFORE verdictLedger's progress(), coverage_gap() or can_push(). They refuse
    without an admission set, and this is the cheap way to satisfy them: pass the `admitted`
    array straight through as their `admission` parameter.

    WHY IT EXISTS. requirements(action='push') is 11,904 bytes, of which the exclusion
    rationale is 9,463 and `admitted` is 303. Asked what it wanted across ~99 calls, the
    consumer answered "ONE FIELD, EVERY TIME: admitted." This is that field.

    It made the cheap tools unreachable. progress() answers "can I proceed" in 3.9 KB but
    REFUSES without the set, so its real cost was 3.9 + 11.9 KB, while inventory() answers
    ungated at 57.9 KB. An agent that wants an answer takes the tool that does not refuse:
    measured over one night, progress 6 calls against 60 for inventory and status.

    Use requirements() when you need WHY a step is excluded, the preconditions, the order of
    operations, or the which_tool_answers_what routing map. Use this when you need the set."""
    return await _guard("admission", action)


@mcp.tool(title='Required gates for an action',
          annotations=ToolAnnotations(title='Required gates for an action', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def requirements(action: str = "push") -> RequirementsResult:
    """⭐⭐ THE SUCCESS CONDITIONS FOR AN ACTION — what must be green, what must NOT block you,
    the preconditions, the order to do them in, and which tool answers which question.

    ⚠⚠ THE ADMISSION SET LIVES HERE, NOT IN THE LEDGER, AND ASKING THE WRONG ONE HAS A
    MEASURED COST. verdictLedger's `requirements()` returns the type REGISTRY — what may be
    RECORDED. This returns the ADMISSION SET — what must be GREEN. They are deliberately
    different and they are deliberately owned by different systems (separation of duty: if the
    ledger both recorded verdicts and decided sufficiency, one edit could lower the bar).

    Measured 2026-08-30, and it is why this tool exists: for `push` both lists are 20 entries
    and they DIFFER — the ledger marks `rely` required, gitRobot admits `build` instead. Same
    count, 19 shared, so a reader comparing sizes concludes they agree. A caller following the
    ledger's list burns rounds converging `rely`, which this server does not admit here.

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

    Ask this before deciding what blocks you."""
    return await _guard("requirements", action)


@mcp.tool(title='Push state',
          annotations=ToolAnnotations(title='Push state', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def push_status() -> PushStatusResult:
    """Where the last started push got to: none / running / allowed / failed / died.

    ⚠ A `failed` run CARRIES ITS REASON in `output` — git's transcript, including the pre-push
    hook's, which is where a blocked push says WHY. Read it before re-running anything.
    ⛔ It was `null` on every push until 2026-09-16: this read a key the receipt never wrote to
    the audit row, while the transcript sat on that row under `detail`. ZeroParadox re-ran the
    whole pipeline by hand to learn what was already recorded.

    ⚠ `died` DOES NOT MEAN NOTHING WAS PUSHED. The worker is gone and no receipt was written —
    usually a server restart mid-push — but git can be killed AFTER the remote accepted the ref.
    The remote is the only authority: check read(op='ls-remote') or compare origin/<branch>
    against local BEFORE retrying. This differs from preflight_status, where a died run
    provably changed nothing."""
    return await _guard("push_status")


@mcp.tool(title='Fetch from the remote',
          annotations=ToolAnnotations(title='Fetch from the remote', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=True))
async def fetch(prune: bool = False, reason: Optional[str] = None,
                repo_mode: str = "main") -> ReceiptResult:
    """Update remote-tracking refs from origin. Touches no working file, no local branch.

    Run it before pushing so you know whether the remote moved. It cannot destroy anything
    — it is mediated rather than a plain read only because it goes to the network and
    writes refs, and those get an audit row."""
    return await _guard("fetch", prune=prune, reason=reason, repo_mode=repo_mode)


@mcp.tool(title='Switch branch',
          annotations=ToolAnnotations(title='Switch branch', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def switch(branch: str, create: bool = False, reason: Optional[str] = None) -> ReceiptResult:
    """Move HEAD to another branch (create=True makes it). REFUSED while the tree is dirty.

    Git already blocks a switch that would overwrite a file. What this catches is the
    quieter case: carrying uncommitted work across a branch change so it later gets
    committed on a branch it was never written for. There is no acknowledgement flag —
    commit the work, or take a worktree. Both leave it somewhere a person can find it."""
    return await _guard("switch", branch, create=create, reason=reason)


@mcp.tool(title='Merge a branch',
          annotations=ToolAnnotations(title='Merge a branch', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def merge(branch: str, reason: str) -> ReceiptResult:
    """Merge a branch into HEAD (--no-ff). Reason required; gated like any other commit.

    ⭐ A DIRTY TREE DOES NOT BLOCK THIS. Uncommitted work is carried forward and NAMED in the
    receipt's `carried_forward`, split into `expected_local` and `uncommitted_work`.
    Documenting what rode along beats refusing the operation.

    ⚠ CARRIED FORWARD MEANS PATHS THIS MERGE DOES NOT TOUCH. Four things can stop a merge and
    they need FOUR DIFFERENT remedies, so the refusal says which — three of them print nearly
    the same git text, and handing a caller the wrong remedy sends them where there is nothing
    to do:
      · STAGED content            `--no-commit` would sweep the index into the merge commit.
                                  commit(...) it or unstage(paths=[...]), then merge again.
      · UNSTAGED edits to a path  the index is CLEAN, so unstaging is a NO-OP. Commit the
        the merge must update     edits, or work from worktree(action='add'). Retrying does
                                  not help: git refuses before the merge begins.
      · UNTRACKED files occupying the file is in neither index nor HEAD, so neither unstage
        paths the merge creates   nor commit applies. Move or delete them yourself; this
                                  server will not delete an untracked file for you.
      · a real content CONFLICT   decide it in a private checkout; gitRobot cannot choose.

    ⭐ ONE CASE RESOLVES ITSELF, AND ONLY BECAUSE IT IS PROVABLE. If every colliding path is
    ALREADY byte-identical to what the merge would write — HEAD's blob equals the merge-base
    blob, so the merge takes the target's version wholesale, AND the working copy already IS
    that blob — then restoring and re-merging changes NOTHING on disk. Those paths are
    reconciled automatically and listed in the receipt's `reconciled` with the blob id that was
    proved identical. ⛔ If ANY path differs by one byte, nothing is touched and the refusal
    stands: this cannot be aimed at content that would be lost, which is what separates it from
    an `allow_dirty` flag under a longer name.

    ⚠ `switch`, `rebase` and `squash` still refuse a dirty tree. They move you to another
    branch or rewrite history under your working tree; a merge leaves you where you were.

    No squash, no strategy overrides, no --no-verify: a merge needing those is a decision,
    not a mechanical step."""
    return await _guard("merge", branch, reason=reason)


@mcp.tool(title='Rebase — REWRITES HISTORY',
          annotations=ToolAnnotations(title='Rebase — REWRITES HISTORY', readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
async def rebase(onto: str, reason: str) -> ReceiptResult:
    """Rebase HEAD onto a ref. REFUSED while dirty, and refused if it would rewrite commits
    that are ALREADY on the remote.

    That second guard is the important one: rewriting published history breaks every
    checkout that already has it, and the damage only surfaces when someone else pulls.
    gitRobot cannot make that safe, so it declines to be what made it easy — use merge."""
    return await _guard("rebase", onto, reason=reason)


@mcp.tool(title='Squash — REWRITES HISTORY',
          annotations=ToolAnnotations(title='Squash — REWRITES HISTORY', readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
async def squash(onto: str, message_file: str, reason: str) -> ReceiptResult:
    """Replace onto..HEAD with ONE commit carrying HEAD's EXISTING tree.

    ⛔ REMEDIATION ONLY — NOT A STANDARD STEP BEFORE A PUSH, and that holds regardless of
    anything below. Squashing routinely would rewrite history on every push to satisfy a rule
    that exists BECAUSE intermediate commits are fetchable, bisectable and citable forever —
    destroying the thing the gate protects — and it pushes you toward one fat commit per push,
    which is worse for review.

    ⚠⚠ THE NUMBERS HERE HAVE BEEN WRONG TWICE, SO THEY ARE STATED CAREFULLY. Measured
    2026-08-30 AFTER the six mechanical checkers moved into the pre-commit HOOK (`1da78b9`):

        pre-fix commits   11/17   stale on check_figures/invariants/moved/negatives/paths/decls
        post-fix commits  17/17   COMPLETE — the full commit admission set
        the tip           17/19   the two REVIEWS, which are never earned at commit time

    ⭐ SO AN INTERMEDIATE COMMIT NOW CARRIES ITS OWN FULL MECHANICAL SET AND HAS STOPPED BEING
    UNSATISFIABLE BY CONSTRUCTION. That is the honest claim. It is NOT "19/19": the two reviews
    are review-family by nature and correctly never recorded at commit time. Earlier versions of
    this docstring said 19/19 (generalising from `62b5b619`, a post-squash SINGLE commit that had
    received a full gate run at preflight — true of it, not of commits) and then 11/19 (true only
    before the fix). Both were corrected by ZeroParadox measuring its own tree.

    ⚠ NOTE the hook, not `batch.py precommit`: that entry point is MANUAL, and wiring recording
    there is how records end up keyed to a tree no commit ever had.

    ⚠ COMMITS MADE BEFORE THAT FIX DO NOT HEAL THEMSELVES — re-running records against CURRENT
    content, not against their trees. Two honest routes, and **prefer the first: it VERIFIES
    those commits instead of erasing them.**

    ROUTE 1 — RECORD AT EACH OLD BASIS. Run 2026-08-30 on four commits, all reaching 17/17:
    worktree(action='add', ref=<sha>), run the six there with ZPLEDGER_BASIS=INDEX and a
    per-commit ZPLEDGER_RUN, then tear down. In a clean detached worktree the index IS that
    commit's tree, so the records key to it — verified landing at four DISTINCT bases.
      ⚠ A FRESH WORKTREE HAS NO `.lake`, so check_paths WITHHOLDS (exit 3, "it skipped a class")
        rather than recording a partial PASS. Correct behaviour, and it leaves the commit at
        16/17 still blocking while five green lines suggest success. Bridge it with a directory
        JUNCTION from the worktree's `.lake` to the main checkout's.
      ⛔⛔ REMOVE THE JUNCTION BEFORE THE WORKTREE, NON-RECURSIVELY. **`git worktree remove`
        FOLLOWS JUNCTIONS AND DELETES WHAT THEY POINT AT, RETURNING 0** — measured 2026-08-30,
        target destroyed while git reported success. If it targets the pinned Mathlib, removing
        the worktree destroys the dependency. `worktree(action='remove')` now REFUSES when it
        finds a reparse point inside and names it, so the hazard is guarded rather than only
        documented — but clear the link yourself first: PowerShell
        `[System.IO.Directory]::Delete($p, $false)`, then verify the target still exists.
        ⚠ An earlier version of this note said `shutil.rmtree` made it safe. That is TRUE and
        IRRELEVANT: rmtree is the ORPHAN path; a registered worktree is removed by git. The
        safety argument was about a different code path than the one that runs — and
        `os.path.islink()` returns FALSE for a junction, so the obvious guard never fires.
      ⚠ CHECK THE RECORD LINE, NOT THE EXIT CODE. Exit 0 is not proof anything was recorded —
        this procedure demonstrated that on its own first attempt.

    ROUTE 2 — SQUASH. Genuinely the backlog case this tool is for, but it erases rather than
    answers, and it destroys any already-complete commits in the range along with the rest.

    THE MESSAGE IS READ FROM A FILE, never passed as an argument — same as commit.
    A squash message summarises N commits, so it is longer and likelier to carry prose,
    quotes and non-ASCII than an ordinary one; argv breaks on length, quoting and
    encoding. Write it to a file and pass the path.

    WHY IT EXISTS: can_push walks EVERY commit in the range, not the tip. Intermediate
    commits from a long remediation typically recorded nothing, so a push of 31 commits
    is refused 31/31 even when the tip is fully green. Measured: squashing turned
    `short 31/31` into `short 1/1`. It RELAXES NO GATE — it makes the published history
    equal to the tree that actually passed, so nothing rides along unexamined.

    VERDICTS SURVIVE IT. Coverage is content-keyed on (step, path, blob), and this
    reuses HEAD's tree OBJECT by id rather than rebuilding it, so an identical tree
    inherits every recorded verdict. Measured against a probe commit of this exact
    shape: inventory was byte-identical to HEAD's. You do NOT re-run the sweep.

    Built on commit-tree, not `reset --soft` + commit: nothing reads or writes the
    index or the working tree. REFUSED while dirty, on a detached HEAD, on an empty
    range, and — the one that matters — if any commit in the range is already on the
    remote. Confirm that yourself first with
    read(op='branch', args=['-r','--contains','<oldest sha>']); empty means unpublished.

    The receipt names old_tip. The replaced commits become unreferenced, not deleted —
    that sha is how you get them back before gc."""
    return await _guard("squash", onto, message_file, reason=reason)


@mcp.tool(title='Delete a branch',
          annotations=ToolAnnotations(title='Delete a branch', readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
async def branch_delete(name: str, reason: str) -> ReceiptResult:
    """Delete a branch — SAFE delete only. Reason required.

    A branch whose commits are not merged anywhere is REFUSED rather than force-deleted:
    those commits would survive only in the reflog, which expires. Merge or tag them first.
    There is no force-delete here and no parameter that reaches one."""
    return await _guard("branch_delete", name, reason=reason)


@mcp.tool(title='Attest a passed commit gate',
          annotations=ToolAnnotations(title='Attest a passed commit gate', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def attest(run_id: str, tree: str) -> AttestResult:
    """For the consumer's pre-commit HOOK, during a gitRobot commit/merge: did gitRobot's own gate
    already pass for exactly this staged tree in this run? (Tim, 2026-10-03.)

    run_id = $GITROBOT_RUN_ID (set by gitRobot on the `git commit` it launches); tree = the hook's
    own `git write-tree`. `attested: true` ONLY when the run's gate passed, its git commit is in
    flight now, the tree matches what the gate passed on AND the current index, and tools/verify
    is byte-identical on disk. SINGLE-USE. Anything else is `attested: false` with `why` — and the
    hook must then run in full. Unreachable or erroring must also mean: run in full.
    ⚠ Not read-only: a yes CONSUMES the attestation, and every answer is audited."""
    return await _guard("attest", run_id, tree)


@mcp.tool(title='Open or read a pull request',
          annotations=ToolAnnotations(title='Open or read a pull request', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def pull_request(action: str, reason: str, head: Optional[str] = None,
                       base: Optional[str] = None, title: Optional[str] = None,
                       body_file: Optional[str] = None,
                       number: Optional[int] = None) -> ReceiptResult:
    """OPEN a GitHub pull request, read one's STATUS, or refresh the BODY of one gitRobot opened.

    action='open'        head, base, title, body_file (a FILE, like a commit message). Refused
                         unless (head, base) is in gitRobot's config/pull_requests.v1.json AND the
                         remote branch is exactly the local head (push first). An open PR for the
                         same pair is RETURNED, never duplicated. Receipt: pull_request.{number,url}.
    action='status'      number. Read-only: state, mergeability, checks, and whether the PR head
                         matches your local branch.
    action='update_body' number, body_file. Only for a PR this server's audit says it opened.

    ⛔ There is NO merge, approve, close or edit-of-others: merging into main is the owner's act.
    ⚠ openWorldHint: this acts on GitHub as the repository owner's account, through `gh`."""
    return await _guard("pull_request", action, reason=reason, head=head, base=base,
                        title=title, body_file=body_file, number=number)


@mcp.tool(title='Create a tag',
          annotations=ToolAnnotations(title='Create a tag', readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False))
async def tag_create(name: str, reason: str, message_file: Optional[str] = None) -> ReceiptResult:
    """Create an annotated tag. There is deliberately NO tag deletion.

    A pushed tag is a public marker other things reference — here, releases mint permanent
    DOIs. Removing one is not an agent decision, so the verb does not exist; supersede a
    wrong tag with a corrected one."""
    return await _guard("tag_create", name, reason=reason, message_file=message_file)


@mcp.tool(title='Remove files',
          annotations=ToolAnnotations(title='Remove files', readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
async def remove_files(paths: list[str], reason: str, cached: bool = False,
                       repo_mode: str = "main") -> ReceiptResult:
    """`git rm` on NAMED paths. No bulk form, reason required.

    cached=True untracks the file but leaves it on disk. Without it the file is deleted, so
    a path carrying uncommitted modifications is REFUSED — git would need -f to discard
    them, and -f is not available here."""
    return await _guard("remove_files", paths, reason=reason, cached=cached,
                        repo_mode=repo_mode)


@mcp.tool(title='Subjects for a ledger record',
          annotations=ToolAnnotations(title='Subjects for a ledger record', readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def ledger_subjects(observed: dict, ref: str = "INDEX") -> ReceiptResult:
    """{basis, subjects, skipped} — the identity of what a gate is about to certify.

    `observed` is REQUIRED: {path: the git blob id YOU ACTUALLY READ}. This tool
    VERIFIES your reading against `ref`; it will NOT derive one for you.

    That inversion is the whole point. A deriving implementation reads the index at
    RECORD time, which for a checker is milliseconds after the read and fine — but for
    a review agent it is minutes, and the silent case is: you read blob X, the file
    changes to Y and is STAGED, and at record time index == worktree == Y so no fence
    fires and the record names Y. The verdict then certifies content nobody examined.
    Supplying what you saw makes that unrepresentable.

    `ref="INDEX"` (the default) is the case that matters — a gate reviews what is
    STAGED, before the commit exists — and it is why this is Tier 2 rather than a
    read: it runs `write-tree`, which materialises the index into tree objects. That
    touches no ref, no index and no working tree, and is idempotent for an unchanged
    index. HEAD and any tree-ish also work, for post-commit recording.

    ⚠ `skipped` is never silent. Every fenced path returns with its reason and BOTH
    blob ids — untracked, not repo-relative, or drifted since you read it. A caller
    that hands over eight paths and records four subjects without noticing has
    recorded a narrower verdict than it believes."""
    return await _guard("ledger_subjects", observed, ref=ref)


@mcp.tool(title='Add or remove a worktree',
          annotations=ToolAnnotations(title='Add or remove a worktree', readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False))
async def worktree(action: str, ref: Optional[str] = None, name: Optional[str] = None) -> ReceiptResult:
    """Private throwaway checkouts — the sanctioned alternative to every refused operation.

    action='add' (ref defaults to HEAD) creates a detached worktree under a scratch area
    OUTSIDE the repository, with its own HEAD, index and working tree: nothing done there can
    reach the caller's FILES. action='list' shows them; action='remove' with the path from
    add tears one down. This is the answer whenever you want a clean slate — it is why
    reset --hard, checkout -- ., clean and stash are refused rather than merely discouraged.

    action='reap' sweeps ABANDONED worktrees and runs hourly on its own — the server is a
    long-lived process, so nobody has to remember. CLEAN worktrees go at 48h; DIRTY ones get
    seven days, because destroying uncommitted work while reporting success is the failure
    the refused verbs above exist to prevent, and a timer doing it is the same act unwatched.
    Commits survive either way — a detached worktree's objects live in the shared store — so
    only uncommitted state is ever at risk. The main checkout is excluded structurally, a
    refused remove is reported rather than forced, and paths named as SESSION STATE in the
    policy do not count toward dirtiness: the question is whether a tree holds work someone
    would lose, and a round counter is not work.

    ⭐⭐ A VERDICT RECORDED FROM IN HERE IS A REAL VERDICT, AND THAT IS THE DESIGN WORKING —
    NOT A LEAK AND NOT A GAP. A verdict binds to `(step, path, git_blob_id)`: the CONTENT is
    what it is about, and where the agent stood when it looked is not part of the claim. A
    worktree holding the same bytes resolves to the same tree because that is what a content
    hash means. **Recording from a worktree is SUPPORTED and correct** — an earlier draft of
    this note called it a hazard, which would have made a virtue read as a defect and pushed
    the next reader toward wanting location to matter. It must not.

    ⚠ WHAT THE WORKTREE ISOLATES IS FILES. It gives you somewhere to change bytes without
    touching the caller's checkout. It does not, and should not, give you a scratch LEDGER —
    there is exactly one stream and every verdict in it is about real content.

    ⚠⚠ SO THE THING TO KNOW IS ABOUT PROBES, NOT ABOUT WORKTREES. Measured 2026-09-06: a
    `/rely` round testing whether `--failing-file` worked emitted
    `rely@def0143fcd1ab84264234ebcbbc3c320737edf6e#0` — FAIL, tier A, reason "probe reason -
    do not use". Correctly keyed, correctly stored, and still blocking a `tag`, because `rely`
    is admitted there. The record is not wrong. **It is a test that had nowhere else to go.**

    ⭐ THERE IS A DRY RUN AND IT IS `validate`. verdictLedger exposes `validate(record)` —
    "Pure, no write — use it to check a record BEFORE appending", returning every V-rule
    violation at once. Exercising the recording path costs nothing and appends nothing. Use
    it for anything whose purpose is to find out whether a command works.

    action='remove' also accepts any path git itself lists as a worktree of this repo (never
    the main checkout), so leftovers from other sessions can be cleaned up. action='prune'
    drops the administrative records of worktrees whose directories are already gone."""
    return await _guard("worktree", action, ref=ref, name=name)


# -- Explanation + the log ----------------------------------------------------

@mcp.tool(title='Explain a past decision',
          annotations=ToolAnnotations(title='Explain a past decision', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def explain(refusal_id: str) -> ExplainResult:
    """Why an operation was refused, and exactly what discharges it.

    Every refusal returns a `refusal_id`; pass it here for the long form."""
    return await _guard("explain", refusal_id)


@mcp.tool(title='Audit history',
          annotations=ToolAnnotations(title='Audit history', readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False))
async def history(limit: int = 20, full: bool = False, op: Optional[str] = None,
                  decision: Optional[str] = None) -> HistoryResult:
    """The append-only operation log: every mutating call, ALLOWED OR REFUSED.

    The refused half matters as much as the allowed half - a log that only records successes
    cannot answer "did this guard ever fire?", which is the question that matters after an
    incident. Tier 3 reads are not logged; they change nothing.

    SUMMARY BY DEFAULT: ts, op, decision, head, branch, actor, reason - one line per
    operation. GRB-4 measured limit=30 returning 194,296 characters across 818 lines,
    which had to be dumped to a file and grepped; a tool that must be post-processed
    to be used has the wrong default. `full=True` returns the whole record, and the
    count of anything omitted is always reported.

    Filter with `op=` ("push", "commit", ...) or `decision=` ("refused", "allowed")
    to answer the incident question directly rather than by reading everything."""
    return await _guard("history", limit=limit, full=full, op=op,
                        decision=decision)


def _start_worktree_reaper() -> None:
    """Sweep abandoned worktrees on a timer.

    ⭐ Tim, 2026-09-08: *"it's already a long-lived process.. just remove anything more than
    48 hours old."* That is the whole argument — a teardown step in a brief is a step that
    will eventually not happen, and D1 (a reviewer authors its fix in its own worktree) turns
    the leak from incidental into one per review round.

    ⚠ STARTED FROM `main()` ONLY, never from `GitRobot.__init__`. A thread that deletes
    directories must not come along for the ride when a test or a script constructs an engine.
    """
    import threading

    def _sweep() -> None:
        while True:
            try:
                callctx.set_caller("internal", None)
                GitRobot(REPO, data_path=DATA, actor="reaper").worktree("reap")
            except Exception:
                # ⚠ NEVER let the sweep kill the server. A reaper that takes the git surface
                # down with it has done more damage than the leak it was cleaning.
                pass
            time.sleep(3600)

    threading.Thread(target=_sweep, name="worktree-reaper", daemon=True).start()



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
    """The fleet vocabularies as DATA — the same content `docs://gitrobot/vocabulary` serves.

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
    # Not routed through `_guard` (its refusal must keep `satisfied_when`), so it logs its own
    # tool_calls row: a subagent that only reads the vocabulary is still an instance that called.
    call = _client_call_id()
    callctx.set_caller("mcp", _session_id(), _client_info(), call[0])
    try:
        out = {"ok": True, **as_payload(name)}
        _log_call("vocabulary", call, "returned")
        return out
    except UnknownVocabulary as exc:
        _log_call("vocabulary", call, "error", UsageError.error_type)
        # Mapped to THIS server's usage refusal. mcpcommon cannot import gitRobot's error
        # classes without inverting the dependency, so the shared raise carries the two fields
        # a refusal owes and each server puts its own envelope on them.
        return {"ok": False, "error_type": UsageError.error_type, "error": str(exc),
                "satisfied_when": exc.satisfied_when}
    except BaseException as exc:
        _log_call("vocabulary", call, "raised", exception=type(exc).__name__)
        raise


@mcp.resource(
    "docs://gitrobot/readme",
    name="gitrobot README",
    title="gitRobot - mediated git, and what it refuses",
    description=("The tier model and threat model, why preflight is split from push, why reset --hard / clean / stash are not exposed, and the limits of each layer. Served from the repository so a caller never has to find it by "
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
    "docs://gitrobot/vocabulary",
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
    # Fail loudly at startup if the configured repository is not there, rather
    # than mysteriously on the first call.
    GitRobot(REPO, data_path=DATA, actor=ACTOR).git.require_repo()
    # ⚠ NOT `mcp.run(transport="streamable-http")`. That builds the Starlette app and
    # starts uvicorn in one call with no seam to install middleware; `serve` does the
    # same two steps with the HTTP call log wrapped around the app. Behaviour with
    # ZPLOG_ENABLED=0 is identical to the old line.
    _start_worktree_reaper()
    _serve_with_call_log(mcp, "gitRobot")


if __name__ == "__main__":
    main()
