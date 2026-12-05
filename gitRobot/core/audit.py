"""Append-only operation log — one record per mutating call, ALLOWED OR REFUSED.

⚠ The "or refused" half is the point, and it comes from a defect measured in the
consumer project: its push gate spends real time and real money per run and
writes no file at all when everything passes, because it only writes on a
finding. Afterwards, *"judged clean"* and *"never ran"* are indistinguishable —
and that is exactly the state in which a control quietly stops working.

So: every Tier 1 and Tier 2 call appends a line, whatever the outcome. A refusal
is as much a fact about what happened as a push is.

Tier 3 reads are NOT audited. They change nothing, and the volume would bury the
signal this log exists to keep.

Same shape and discipline as the sibling registry's audit sidecar: JSONL, one
record per line, never mutated, never rewritten.
"""

from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
import sys as _sys
from pathlib import Path as _Path
_root = _Path(__file__).resolve().parents[2]
if str(_root) not in _sys.path:
    _sys.path.insert(0, str(_root))
from mcpcommon.vocabulary import DECISIONS as _DECISIONS
from mcpcommon.vocabulary import REFUSAL_CLASSES as _REFUSAL_CLASSES
from mcpcommon.appendlog import append_line as _append_line
from core import callctx as _callctx

from typing import Any, Iterator, Optional


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()



# ⛔⛔ EVERY AUDIT ROW PASSES THROUGH `append`, WHICH IS WHY THE CHECK LIVES HERE AND NOT AT THE
# TWENTY-ODD CALL SITES. Measured 2026-09-10: `mcpcommon.vocabulary.DECISIONS` published four
# values while this server emitted FIVE -- `started`, written by both `preflight` and `push` and
# read back by `preflight_status`, appeared in no published list. Nothing could catch it because
# NOTHING BOUND THE TABLE TO THE CODE; the consolidation that fixed `error_type` did not reach
# `decision`, and the two look identical sitting in one dict.
#
# ⭐ Same shape as `_kind()` in errors.py, deliberately: raise rather than coerce, so a value this
# fleet has not published cannot reach an audit row that a caller will later enumerate.
def _decision(name: str) -> str:
    """The shared value, and a hard failure if this server invents one nobody published."""
    if name not in _DECISIONS:
        raise AssertionError(
            "decision %r is not in mcpcommon.vocabulary.DECISIONS. Add it there so every caller "
            "can enumerate what an audit row may say, rather than defining it here." % name)
    return name



def _refusal_class(decision: str, refusal_class):
    """A refused row must say why, from the published set; any other row carries null.
    Checked here because every row passes through `append`, so a refusal path that forgets
    its class fails loudly instead of writing an unclassifiable row."""
    if decision == "refused":
        if refusal_class not in _REFUSAL_CLASSES:
            raise AssertionError(
                "a refused row needs refusal_class from mcpcommon.vocabulary.REFUSAL_CLASSES "
                "(%s); got %r" % (", ".join(_REFUSAL_CLASSES), refusal_class))
        return refusal_class
    if refusal_class is not None:
        raise AssertionError("refusal_class is only for refused rows, not %r" % decision)
    return None



# ⭐⭐ STORAGE BACKENDS, 2026-12-04. Measured that day: the server held 2,735 MB private memory
# because every status/history/explain call parsed the whole 96.6 MB log into dicts (~340 MB per
# read; overlapping reads stacked and Python kept the peak). Tim chose to move the log to SQLite,
# the same route the verdict ledger took that morning (mcpcommon/sqlitelog.py says how it
# differs). `GITROBOT_AUDIT_BACKEND`:
#   jsonl   (default) the file at `path` is the log.
#   sqlite  `<path>.sqlite3` is the log. The file at `path` becomes an append-only MIRROR,
#           written by `core.cli audit-db-mirror` in its own process, never by this server and
#           never read back.
# ⛔ Each mode refuses the other's state rather than guessing: jsonl with a database beside it
# would write rows the database never sees, and sqlite with no database beside a non-empty file
# would start an empty history and answer "no refusal with that id" about real ones.
BACKENDS = ("jsonl", "sqlite")

# The fields the engine looks rows up by. Derived from each line and recomputed by `verify`.
def _refusal_key(r: dict):
    d = r.get("detail")
    if isinstance(d, str) and d.startswith("[") and "]" in d:
        return d[1:d.index("]")]
    return None


INDEX_COLUMNS = {
    "op": lambda r: r.get("op"),
    "decision": lambda r: r.get("decision"),
    "head": lambda r: r.get("head"),
    "run_id": lambda r: r.get("run_id"),
    "refusal_key": _refusal_key,
}
# ⚠ ("op",) beside ("op", "decision"): `history(op=...)` orders one op's rows by seq, which the
# composite index cannot serve without sorting them all (measured 96 ms against 3 ms).
INDEXES = (("op", "decision"), ("op",), ("run_id",), ("refusal_key",))


class AuditLog:
    def __init__(self, path: str | os.PathLike, *, backend: Optional[str] = None):
        self.path = Path(path)
        self.backend = backend or os.environ.get("GITROBOT_AUDIT_BACKEND", "jsonl")
        if self.backend not in BACKENDS:
            from core.errors import ConfigError
            raise ConfigError(f"GITROBOT_AUDIT_BACKEND={self.backend!r} is not one of {BACKENDS}")
        self.db_path = Path(str(self.path) + ".sqlite3")
        self._log = None
        if self.backend == "sqlite":
            from mcpcommon.sqlitelog import SqliteLog
            self._log = SqliteLog(self.db_path, INDEX_COLUMNS, INDEXES)

    def _state_check(self) -> None:
        """Refuse a store whose files say the OTHER backend owns it. Checked on every read and
        write, because the server builds a fresh AuditLog per call and a restart with the wrong
        environment is exactly the moment this has to fire."""
        from core.errors import ConfigError
        if self.backend == "jsonl" and self.db_path.exists():
            raise ConfigError(
                f"the audit log is configured as jsonl but {self.db_path} exists: the database is "
                f"the log, and {self.path} is only its mirror. Writing here would put rows where "
                f"the database never sees them. Nothing was read or written. Set "
                f"GITROBOT_AUDIT_BACKEND=sqlite, or (to roll back) export the database to "
                f"{self.path} and move it aside.")
        if (self.backend == "sqlite" and not self.db_path.exists()
                and self.path.exists() and self.path.stat().st_size > 0):
            raise ConfigError(
                f"the audit log is configured as sqlite but {self.db_path} does not exist while "
                f"{self.path} holds history. Starting an empty database would hide that history. "
                f"Nothing was read or written. Import it first: `python -m core.cli --data "
                f"{self.path} audit-db-import`, or set GITROBOT_AUDIT_BACKEND=jsonl.")

    def _unavailable(self, exc) -> Exception:
        from core.errors import AuditUnavailable
        return AuditUnavailable(str(exc))

    def append(
        self,
        *,
        actor: str,
        op: str,
        args: Any,
        decision: str,
        head: Optional[str] = None,
        branch: Optional[str] = None,
        tree: Optional[dict] = None,
        gates: Optional[list[dict]] = None,
        reason: Optional[str] = None,
        detail: Optional[str] = None,
        alternative: Optional[str] = None,
        run_id: Optional[str] = None,
        refusal_class: Optional[str] = None,
        repo: Optional[str] = None,
        # ⛔⛔ WHICH REPOSITORY BY URL, NOT BY ALIAS. Added 2026-09-25 on Tim's question:
        # *"origin main should be safe in theory, as long as the URL it means doesn't change."*
        # It was not pinned and nothing verified it. `repo` above names the local TREE the row
        # touched; this names the REMOTE the push targets, and the two are different objects —
        # one tree can push anywhere `origin` currently points.
        # ⚠ `origin` is a LOCAL ALIAS, so every sentence containing "origin/main" is routed
        # through a mutable config value. Measured the same day: the consumer's checkout had a
        # SECOND remote named `fake` aimed at a scratchpad temp directory, left by a probe.
        # ⭐ DISCLOSURE, never a gate: a push to a deliberately different remote is legitimate
        # (`.claude-local` has its own). What this removes is the silence.
        remote_url: Optional[str] = None,
    ) -> dict:
        decision = _decision(decision)
        """Append one immutable record and return it.

        ``decision`` is one of ``started`` / ``allowed`` / ``refused`` / ``failed``:
        started = the work was launched and its outcome is not yet known;
        allowed = it ran; refused = policy said no and nothing ran;
        failed = policy allowed it and git or a gate rejected it.

        ⚠ ``started`` exists because an outcome-only log cannot distinguish a run
        that FAILED from one that never happened. A long gate run was killed
        mid-flight by the process supervisor and left no trace at all — §7's own
        lesson ("judged clean" vs "never ran") recurring one door over. A start
        row plus ``pid`` makes an interrupted run detectable afterwards instead of
        invisible: a ``started`` row with no matching outcome, written by a pid
        that is no longer this process, is a run that died.

        ``alternative`` is persisted so a refusal's long form survives a restart —
        ``explain`` must not degrade to "the durable copy is the audit record"
        when the audit record is where it should have been all along.
        """
        record = {
            "ts": _now_iso(),
            "actor": actor,
            "op": op,
            "args": args,
            "decision": decision,
            # ⚠ Only when the caller resolved one, so ordinary local ops are not padded with a
            # null — but a push that COULD NOT resolve it passes "unresolved" rather than None,
            # because an absent field reads as "nothing to say" and that is the wrong claim.
            **({"remote_url": remote_url} if remote_url else {}),
            # ⛔⛔ THE ROW MUST NAME WHICH REPOSITORY IT TOUCHED, AND UNTIL 2026-09-20 IT DID NOT.
            # Two repositories flow through one gitRobot — the main checkout and `.claude-local`
            # via `repo_mode` — and a row carried `head`, `branch` and `tree` from the right
            # target while never saying WHICH target. Measured that day: I read a `push allowed`
            # row and reported to the consumer that their fast-forward had probably landed. It
            # was a push of the PRIVATE repo to a different remote entirely.
            #
            # ⚠⚠ AND THE MISREADING RAN IN THE SAFE-LOOKING DIRECTION — it says work landed that
            # did not. ZeroParadox's framing, and it is the right one: *"an audit entry that does
            # not name its repo is one `repo_mode` away from being read as the other tree."*
            #
            # ⚠ `branch: master` WAS the tell, because main's work lands on `illustrated` and
            # never on master — but that decodes only for a reader who already knows this
            # project's branch convention. **A log that requires local knowledge to read
            # correctly is a log that will be read incorrectly by everyone else**, which is the
            # whole argument for naming the object rather than leaving it inferable.
            "repo": repo,
            "head": head,
            "branch": branch,
            "tree": tree,
            "gates": gates or [],
            "reason": reason,
            "detail": detail,
            "alternative": alternative,
            "run_id": run_id,
            "pid": os.getpid(),
            # Why a refusal was refused; null on every other decision.
            "refusal_class": _refusal_class(decision, refusal_class),
            # Always present, null when unknown: see core/callctx.py.
            **_callctx.current(),
        }
        # ⛔⛔ THROUGH THE FLEET'S ONE APPEND GATE. Measured 2026-11-11 14:32:09 UTC: two
        # `ledger_subjects` calls 2 ms apart both wrote at the SAME end offset of this file, one
        # row was lost, and a `}}` fragment made every full read raise. See mcpcommon/appendlog.py.
        # ⚠ New rows end in LF. Rows before 2026-11-11 end in CRLF (text mode on Windows);
        # `read()` strips both.
        line = json.dumps(record, ensure_ascii=False) + "\n"
        self._state_check()
        if self._log is not None:
            from mcpcommon.sqlitelog import LogUnavailable
            try:
                self._log.append(line.encode("utf-8"), record)
            except LogUnavailable as exc:
                raise self._unavailable(exc) from exc
        else:
            _append_line(self.path, line)
        return record

    # -- reading -----------------------------------------------------------------------------------
    #
    # ⛔ NEVER LOAD THE WHOLE LOG TO ANSWER A QUESTION ABOUT A FEW ROWS. Every reader below asks
    # for the rows it needs, filtered by `where` (field -> value, exact equality). On sqlite the
    # indexed fields are pushed into the query and every row is still re-checked here in Python,
    # so the index narrows and the record decides. On jsonl the file is streamed and only matches
    # are kept.

    def rows(self, where: Optional[dict] = None, *, reverse: bool = False,
             limit: Optional[int] = None) -> Iterator[dict]:
        """Matching records in log order (newest first with `reverse`), at most `limit`."""
        where = dict(where or {})
        self._state_check()

        # ⚠ A DERIVED key (`refusal_key`) is not a field on the record, so it is compared through
        # its extractor. Measured 2026-12-04: comparing `r.get("refusal_key")` matched nothing on
        # either backend, `explain` lost every persisted refusal, and the parity test passed
        # because both sides answered `[]`.
        def ok(r):
            return all((INDEX_COLUMNS[k](r) if k in INDEX_COLUMNS else r.get(k)) == v
                       for k, v in where.items())

        if self._log is not None:
            from mcpcommon.sqlitelog import LogUnavailable
            indexed = {k: v for k, v in where.items() if k in INDEX_COLUMNS}
            pushed = limit if len(indexed) == len(where) else None
            n = 0
            try:
                for raw in self._log.select(indexed, reverse=reverse, limit=pushed):
                    r = json.loads(raw)
                    if ok(r):
                        yield r
                        n += 1
                        if limit and n >= limit:
                            return
            except LogUnavailable as exc:
                raise self._unavailable(exc) from exc
            return
        if not self.path.exists():
            return
        if reverse:
            keep: deque = deque(maxlen=limit or None)
            for r in self._stream():
                if ok(r):
                    keep.append(r)
            yield from reversed(keep)
            return
        n = 0
        for r in self._stream():
            if ok(r):
                yield r
                n += 1
                if limit and n >= limit:
                    return

    def _stream(self) -> Iterator[dict]:
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)

    def count(self, where: Optional[dict] = None) -> int:
        """How many records match. ⚠ The refusal ids of commit, preflight, push and merge are
        built from `count()` with no filter, so it must equal what `len(read())` always gave:
        non-blank rows only."""
        where = dict(where or {})
        if self._log is not None and all(k in INDEX_COLUMNS for k in where):
            self._state_check()
            from mcpcommon.sqlitelog import LogUnavailable
            try:
                return self._log.count(where)
            except LogUnavailable as exc:
                raise self._unavailable(exc) from exc
        return sum(1 for _ in self.rows(where))

    def read(self, limit: Optional[int] = None) -> list[dict]:
        """Every record, or the most recent `limit`, oldest first. ⚠ Loads them all into memory:
        for tests and small logs. Server paths use `rows`, `last_where` and `count`."""
        if limit:
            return list(reversed(list(self.rows(reverse=True, limit=limit))))
        return list(self.rows())

    def last_where(self, **match: Any) -> Optional[dict]:
        """The most recent record matching every given field. Used by the push
        gate to find a passing preflight for the current HEAD."""
        return next(self.rows(match, reverse=True, limit=1), None)
