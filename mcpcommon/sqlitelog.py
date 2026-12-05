"""An append-only line log held in SQLite, with a byte-identical JSONL export and side mirror.

⭐⭐ WHY THIS EXISTS. Measured 2026-12-04: gitRobot held 2,735 MB private memory because every
status/history/explain call parsed its whole 96.6 MB, 65,826-row `git_ops.jsonl` into dicts
(~340 MB a read; overlapping reads stacked, and Python kept the peak). The verdict ledger had the
same shape and moved to SQLite the same day (`verdictLedger/core/sqlstore.py`). Tim, 2026-12-04,
asked to take gitRobot's history straight to SQLite rather than patch the reads.

⚠ THIS IS NOT A COPY OF THE LEDGER'S STORE, AND THE DIFFERENCE IS DELIBERATE. The ledger
normalises its rows (one copy of each subject list) and REBUILDS each line from parts, so it has to
prove every rebuild. This log stores each line's EXACT BYTES, terminator included, so byte identity
holds by construction: an export is the stored bytes, checked against their hash. Lookups use
index columns the caller derives from each parsed line; `verify` recomputes them, so an index that
disagrees with its line is a finding, never a silently wrong answer.

THE RULES, the same ones the ledger cutover was held to:
  · the database is the truth; the JSONL file beside it is an append-only MIRROR written by a
    separate process, never read back (Tim, 2026-12-04: "The goal is not to make the json back
    into the source of Truth.")
  · an import is installed only when its export is byte-identical to the source
  · rows are append-only (triggers abort UPDATE and DELETE on `lines`); every row carries the
    sha256 of its bytes and a hash chain over all rows, and `meta` stamps the head
  · the mirror refuses, and changes nothing, when it is not an exact prefix of the database

Emergency edits (the 2026-11-11 `}}` fragment was one, on this very log): inside ONE transaction,
drop the `lines_no_update` (or `lines_no_delete`) trigger, edit, recreate it from `SCHEMA`; then run
`restamp()`. Until restamped, `verify` reports the edited rows and the mirror refuses, which is the
record that an edit happened.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

from mcpcommon.appendlog import LockTimeout, append_line, cross_process_lock, lock_for

GENESIS_CHAIN = "0" * 64
SCHEMA_VERSION = "1"

# A column value is the field's string, NULL when the field is absent or null, and a tagged JSON
# rendering for anything else, so `= 'x'` and `IS NULL` mean exactly what Python's `==` means.
_NONSTR = "\x00json:"


class LogUnavailable(Exception):
    """The log could not be read or written: absent database, lock not acquired, integrity
    failure, a mirror that no longer agrees. The caller maps it to its own error type."""


class LogUsage(Exception):
    """A malformed request: an unknown column, an existing database on import, a bad source."""

    def __init__(self, what: str, satisfied_when: str):
        self.what, self.satisfied_when = what, satisfied_when
        super().__init__(f"{what} -- satisfied when: {satisfied_when}")


def column_value(v) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, str):
        return v
    return _NONSTR + json.dumps(v, sort_keys=True, ensure_ascii=False)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def chain_next(prev: str, line_sha: str) -> str:
    return hashlib.sha256((prev + line_sha).encode("ascii")).hexdigest()


def _check_line(line: bytes) -> None:
    if not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise LogUsage("a log line must end with exactly one LF and contain no other",
                       "pass one serialised record followed by a single '\\n'")


class SqliteLog:
    """One log: `db_path`, with `columns` = {name: f(record) -> value} derived from each parsed
    line, and `indexes` = tuples of column names (each index also carries `seq`)."""

    def __init__(self, db_path, columns: dict[str, Callable[[dict], object]],
                 indexes: tuple = (), *, timeout: float = 30.0):
        for name in columns:
            if not name.isidentifier():
                raise LogUsage(f"column name {name!r} is not an identifier",
                               "name columns with letters, digits and underscores")
        self.db_path = Path(db_path)
        self.columns = dict(columns)
        self.indexes = tuple(tuple(i) for i in indexes)
        self.timeout = timeout

    # -- schema and connections ------------------------------------------------------------------

    def schema(self) -> list[str]:
        """The DDL, one statement per item. ⚠ Executed one by one inside the caller's
        transaction, never through `executescript`, which COMMITs any open transaction first and
        would split `create`/`restamp` into pieces that can land separately."""
        cols = "".join(f", c_{n} TEXT" for n in self.columns)
        out = [
            "CREATE TABLE IF NOT EXISTS lines (seq INTEGER PRIMARY KEY, line BLOB NOT NULL, "
            f"parsed INTEGER NOT NULL, line_sha TEXT NOT NULL, chain TEXT NOT NULL{cols})",
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
        ]
        out += [f"CREATE INDEX IF NOT EXISTS ix_{'_'.join(i)} ON lines("
                f"{', '.join('c_' + n for n in i)}, seq)" for i in self.indexes]
        out += [
            "CREATE TRIGGER IF NOT EXISTS lines_no_update BEFORE UPDATE ON lines "
            "BEGIN SELECT RAISE(ABORT, 'append-only log: rows are never changed'); END",
            "CREATE TRIGGER IF NOT EXISTS lines_no_delete BEFORE DELETE ON lines "
            "BEGIN SELECT RAISE(ABORT, 'append-only log: rows are never deleted'); END",
            "CREATE TRIGGER IF NOT EXISTS meta_no_delete BEFORE DELETE ON meta "
            "BEGIN SELECT RAISE(ABORT, 'append-only log: meta is never deleted'); END",
        ]
        return out

    def _apply_schema(self, c) -> None:
        for stmt in self.schema():
            c.execute(stmt)

    def connect(self, path=None) -> sqlite3.Connection:
        """Autocommit connection; every transaction is explicit. ⚠ synchronous=FULL: an
        acknowledged row survives a power cut."""
        c = sqlite3.connect(str(path or self.db_path), timeout=self.timeout,
                            isolation_level=None, check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        return c

    def create(self, path=None) -> None:
        path = Path(path or self.db_path)
        if path.exists():
            raise LogUsage(f"{path} already exists", "create only where no database is")
        path.parent.mkdir(parents=True, exist_ok=True)
        c = self.connect(path)
        try:
            c.execute("BEGIN IMMEDIATE")
            self._apply_schema(c)
            self._seed_meta(c)
            c.execute("COMMIT")
        finally:
            c.close()

    def _seed_meta(self, c) -> None:
        c.executemany("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", [
            ("schema_version", SCHEMA_VERSION),
            ("columns", json.dumps(list(self.columns))),
            ("head_seq", "0"), ("head_chain", GENESIS_CHAIN)])

    def _check_columns(self, c) -> None:
        row = c.execute("SELECT value FROM meta WHERE key='columns'").fetchone()
        if row is None or json.loads(row[0]) != list(self.columns):
            raise LogUnavailable(
                f"{self.db_path} was built with columns {row and row[0]}, not "
                f"{list(self.columns)}: this code and this database disagree about what the "
                f"index columns mean. Nothing was read or written.")

    @staticmethod
    def _head(c) -> tuple[int, str]:
        m = dict(c.execute("SELECT key, value FROM meta WHERE key IN ('head_seq','head_chain')"))
        return int(m["head_seq"]), m["head_chain"]

    def _values(self, record: Optional[dict]) -> list:
        if record is None:
            return [None] * len(self.columns)
        return [column_value(f(record)) for f in self.columns.values()]

    # -- writing ---------------------------------------------------------------------------------

    def _insert(self, c, seq: int, prev: str, line: bytes, record: Optional[dict]) -> str:
        lsha = _sha(line)
        chain = chain_next(prev, lsha)
        names = "".join(f", c_{n}" for n in self.columns)
        marks = ", ?" * len(self.columns)
        c.execute(f"INSERT INTO lines(seq, line, parsed, line_sha, chain{names}) "
                  f"VALUES (?, ?, ?, ?, ?{marks})",
                  [seq, line, 0 if record is None else 1, lsha, chain, *self._values(record)])
        return chain

    def append(self, line: bytes, record: dict) -> int:
        """Append one line (its exact bytes, ending LF) and its parsed record, atomically: the
        row, its hash, the chain and the stamped head land together or not at all."""
        _check_line(line)
        if not isinstance(record, dict):
            raise LogUsage("record must be the parsed line, a dict", "pass json.loads(line)")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        c = self.connect()
        try:
            try:
                c.execute("BEGIN IMMEDIATE")           # SQLite's own cross-process writer lock
            except sqlite3.OperationalError as exc:
                raise LogUnavailable(f"write lock on {self.db_path} not acquired within "
                                     f"{self.timeout:.0f}s ({exc})") from exc
            try:
                # ⛔ THE SCHEMA IS CREATED UNDER THE WRITE LOCK, NOT BEFORE IT. Measured
                # 2026-12-04 (the suite under GITROBOT_AUDIT_BACKEND=sqlite): a separate
                # create-then-append let a second thread see the new FILE before its tables
                # existed and fail with "no such table: meta". Idempotent DDL plus INSERT OR IGNORE
                # inside BEGIN IMMEDIATE means exactly one writer seeds it and the rest see it whole.
                self._apply_schema(c)
                self._seed_meta(c)
                self._check_columns(c)
                seq, prev = self._head(c)
                chain = self._insert(c, seq + 1, prev, line, record)
                c.execute("UPDATE meta SET value=? WHERE key='head_seq'", (str(seq + 1),))
                c.execute("UPDATE meta SET value=? WHERE key='head_chain'", (chain,))
                c.execute("COMMIT")
            except BaseException:
                try:
                    c.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            return seq + 1
        except sqlite3.Error as exc:
            raise LogUnavailable(f"could not append to {self.db_path}: {exc}") from exc
        finally:
            c.close()

    # -- reading ---------------------------------------------------------------------------------

    def _where(self, where: Optional[dict]) -> tuple[str, list]:
        clauses, params = ["parsed = 1"], []
        for k, v in (where or {}).items():
            if k not in self.columns:
                raise LogUsage(f"{k!r} is not an index column of {self.db_path.name}",
                               f"filter on one of {sorted(self.columns)}")
            v = column_value(v)
            if v is None:
                clauses.append(f"c_{k} IS NULL")
            else:
                clauses.append(f"c_{k} = ?")
                params.append(v)
        return " AND ".join(clauses), params

    def count(self, where: Optional[dict] = None) -> int:
        """Parsed rows matching `where` (column -> value). Blank lines kept for byte identity
        are never counted, matching a JSONL reader that skips them."""
        if not self.db_path.exists():
            return 0
        sql, params = self._where(where)
        c = self.connect()
        try:
            self._check_columns(c)
            return c.execute(f"SELECT count(*) FROM lines WHERE {sql}", params).fetchone()[0]
        finally:
            c.close()

    def select(self, where: Optional[dict] = None, *, reverse: bool = False,
               limit: Optional[int] = None) -> Iterator[bytes]:
        """The matching parsed lines' bytes, in log order (newest first with `reverse`). Streams
        in batches; the connection closes when the iterator is exhausted or discarded."""
        if not self.db_path.exists():
            return
        sql, params = self._where(where)
        q = (f"SELECT line FROM lines WHERE {sql} ORDER BY seq {'DESC' if reverse else 'ASC'}"
             + (" LIMIT ?" if limit else ""))
        c = self.connect()
        try:
            self._check_columns(c)
            c.execute("BEGIN")                          # one snapshot for the whole iteration
            cur = c.execute(q, params + ([int(limit)] if limit else []))
            while True:
                batch = cur.fetchmany(256)
                if not batch:
                    break
                for (line,) in batch:
                    yield bytes(line)
            c.execute("COMMIT")
        finally:
            c.close()

    # -- verification ----------------------------------------------------------------------------

    def verify(self, c=None) -> dict:
        """Every row: contiguous seq, sha256 of its bytes, the chain, its index columns recomputed
        from the line, and the stamped head. Reports, never raises, on a finding."""
        own = c is None
        c = c or self.connect()
        problems: list = []
        try:
            if own:
                c.execute("BEGIN")
            self._check_columns(c)
            names = "".join(f", c_{n}" for n in self.columns)
            prev, n = GENESIS_CHAIN, 0
            for row in c.execute(f"SELECT seq, line, parsed, line_sha, chain{names} FROM lines "
                                 f"ORDER BY seq"):
                seq, line, parsed, lsha, chain, *cols = row
                line = bytes(line)
                n += 1
                if seq != n:
                    problems.append({"seq": seq, "problem": f"sequence gap: expected {n}"})
                    n = seq
                if _sha(line) != lsha:
                    problems.append({"seq": seq, "problem": "line bytes do not match line_sha"})
                if chain_next(prev, lsha) != chain:
                    problems.append({"seq": seq, "problem": "hash chain broken"})
                prev = chain
                try:
                    _check_line(line)
                    rec = json.loads(line) if line.strip() else None
                except (LogUsage, ValueError):
                    rec, parsed = None, "bad"
                    problems.append({"seq": seq, "problem": "line is neither a JSON object "
                                     "nor blank"})
                if rec is not None and not isinstance(rec, dict):
                    problems.append({"seq": seq, "problem": "line is JSON but not an object"})
                elif parsed != "bad":
                    if (rec is not None) != bool(parsed):
                        problems.append({"seq": seq, "problem": "parsed flag disagrees with line"})
                    elif cols != self._values(rec):
                        problems.append({"seq": seq, "problem": "index columns disagree with "
                                         "the line"})
            head = self._head(c)
            if head != (n, prev):
                problems.append({"seq": None, "problem": f"stamped head {list(head)} is not the "
                                 f"last row {[n, prev]}"})
            if own:
                c.execute("COMMIT")
        finally:
            if own:
                c.close()
        return {"rows": n, "head": [n, prev], "problems": problems[:50],
                "problem_count": len(problems)}

    def restamp(self) -> dict:
        """After a deliberate emergency edit: recompute every row's hash, chain, parsed flag and
        columns, and the head, from the bytes as they now stand. The triggers are dropped and
        recreated inside the same transaction."""
        c = self.connect()
        try:
            c.execute("BEGIN IMMEDIATE")
            try:
                self._check_columns(c)
                c.execute("DROP TRIGGER lines_no_update")
                prev, changed, n = GENESIS_CHAIN, 0, 0
                names = ", ".join(f"c_{k} = ?" for k in self.columns)
                rows = c.execute("SELECT seq, line, line_sha, chain FROM lines ORDER BY seq"
                                 ).fetchall()
                for seq, line, lsha, chain in rows:
                    n += 1
                    line = bytes(line)
                    _check_line(line)
                    rec = json.loads(line) if line.strip() else None
                    if rec is not None and not isinstance(rec, dict):
                        raise LogUsage(f"row {seq} is JSON but not an object",
                                       "fix the row before restamping")
                    nsha = _sha(line)
                    nchain = chain_next(prev, nsha)
                    if (nsha, nchain) != (lsha, chain):
                        changed += 1
                    c.execute(f"UPDATE lines SET seq = ?, parsed = ?, line_sha = ?, chain = ?"
                              f"{', ' + names if names else ''} WHERE seq = ?",
                              [n, 0 if rec is None else 1, nsha, nchain,
                               *self._values(rec), seq])
                    prev = nchain
                c.execute("UPDATE meta SET value=? WHERE key='head_seq'", (str(n),))
                c.execute("UPDATE meta SET value=? WHERE key='head_chain'", (prev,))
                self._apply_schema(c)
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        finally:
            c.close()
        return {"rows": n, "rows_rehashed": changed, "head": [n, prev]}

    # -- export, mirror, import ------------------------------------------------------------------

    def export(self, dest) -> dict:
        """Write every stored line to `dest`, atomically, each checked against its hash and the
        chain re-walked; the first disagreement raises and `dest` is left as it was."""
        dest = Path(dest)
        if not self.db_path.exists():
            raise LogUnavailable(f"no log database at {self.db_path}")
        c = self.connect()
        tmp = dest.with_name(dest.name + ".exporting")
        try:
            c.execute("BEGIN")
            h, n, size, prev = hashlib.sha256(), 0, 0, GENESIS_CHAIN
            dest.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as fo:
                for seq, line, lsha, chain in c.execute(
                        "SELECT seq, line, line_sha, chain FROM lines ORDER BY seq"):
                    line = bytes(line)
                    if _sha(line) != lsha:
                        raise LogUnavailable(f"export refused: row {seq} does not match its "
                                             f"stored hash. {dest} was not changed.")
                    if seq != n + 1 or chain_next(prev, lsha) != chain:
                        raise LogUnavailable(f"export refused: hash chain broken at row {seq}. "
                                             f"{dest} was not changed.")
                    prev = chain
                    fo.write(line)
                    h.update(line)
                    n += 1
                    size += len(line)
                fo.flush()
                os.fsync(fo.fileno())
            if self._head(c) != (n, prev):
                raise LogUnavailable(f"export refused: the stamped head {list(self._head(c))} is "
                                     f"not the last row {[n, prev]}. {dest} was not changed.")
            c.execute("COMMIT")
            os.replace(tmp, dest)
        finally:
            c.close()
            if tmp.exists():
                tmp.unlink()
        return {"records": n, "bytes": size, "sha256": h.hexdigest(), "head": [n, prev],
                "dest": str(dest)}

    @staticmethod
    def _state_path(dest: Path) -> Path:
        return Path(str(dest) + ".mirror.json")

    @staticmethod
    def _last_line(path: Path, size: int) -> bytes:
        with open(path, "rb") as fh:
            pos, buf = size, b""
            while pos > 0:
                step = min(1 << 20, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
                i = buf.rfind(b"\n", 0, len(buf) - 1)
                if i != -1:
                    return buf[i + 1:]
            return buf

    def mirror(self, dest, *, verify: bool = False, lock_seconds: float = 60.0) -> dict:
        """Bring the side mirror up to date, append-only.

        · no mirror yet: written in full by `export`.
        · otherwise the mirror must be an exact prefix of the database. Cheap check (every run):
          its size is what the last run recorded and its last line's sha256 is that row's stored
          hash. If that fails, or with `verify`, every mirror line is compared byte for byte AND
          the whole database is verified (hashes, chain, index columns, head).
        · then only the missing rows are appended, each checked, in one fsynced write.

        Refuses, leaving the mirror untouched, when the mirror is not a prefix (it names the first
        differing line) or is longer than the database. With `verify`, returns the sha256 of the
        whole mirror, which is what a backup must carry."""
        dest = Path(dest)
        if not self.db_path.exists():
            raise LogUnavailable(f"no log database at {self.db_path}")
        state_path = self._state_path(dest)
        now = datetime.now(timezone.utc).isoformat()
        if not dest.exists():
            rep = self.export(dest)
            if verify:
                v = self.verify()
                if v["problems"]:
                    dest.unlink()
                    raise LogUnavailable(f"database verification failed: {v['problems'][:3]}")
            state_path.write_text(json.dumps({"seq": rep["records"], "bytes": rep["bytes"],
                                              "updated": now}), encoding="utf-8")
            return {"mode": "created", "records": rep["records"], "appended": rep["records"],
                    "bytes": rep["bytes"], "sha256": rep["sha256"], "dest": str(dest),
                    "verified": True}
        try:
            with cross_process_lock(dest, lock_seconds):
                return self._mirror_locked(dest, state_path, verify, now)
        except LockTimeout as exc:
            raise LogUnavailable(str(exc)) from exc

    def _mirror_locked(self, dest: Path, state_path: Path, verify: bool, now: str) -> dict:
        c = self.connect()
        try:
            c.execute("BEGIN")
            total = c.execute("SELECT count(*) FROM lines").fetchone()[0]
            size = dest.stat().st_size
            try:
                st = json.loads(state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                st = None
            known = None
            if not verify and st and st.get("bytes") == size:
                if st.get("seq") == 0 and size == 0:
                    known = 0
                elif st.get("seq", 0) > 0:
                    row = c.execute("SELECT line_sha FROM lines WHERE seq = ?",
                                    (st["seq"],)).fetchone()
                    if row and _sha(self._last_line(dest, size)) == row[0]:
                        known = st["seq"]
            h = None
            if known is None:
                if verify:
                    v = self.verify(c)
                    if v["problems"]:
                        raise LogUnavailable(
                            f"database verification failed ({v['problem_count']} problem(s), "
                            f"first {v['problems'][:3]}); the mirror was not changed")
                h = hashlib.sha256()
                rows = c.execute("SELECT seq, line, line_sha FROM lines ORDER BY seq")
                known = 0
                with open(dest, "rb") as fh:
                    for raw in fh:
                        h.update(raw)
                        row = rows.fetchone()
                        if row is None:
                            raise LogUnavailable(
                                f"the mirror {dest} has more lines than the database has rows "
                                f"({total}): the database lost rows the mirror recorded, or the "
                                f"mirror belongs to another database. The mirror was not changed.")
                        seq, line, lsha = row
                        if raw != bytes(line) or _sha(raw) != lsha:
                            raise LogUnavailable(
                                f"the mirror {dest} differs from the database at line {seq}: the "
                                f"database no longer holds what was recorded there (an emergency "
                                f"edit, or damage). The mirror was not changed; it is the record "
                                f"of what was.")
                        known = seq
            appended = 0
            if known < total:
                chunks = []
                for seq, line, lsha in c.execute(
                        "SELECT seq, line, line_sha FROM lines WHERE seq > ? ORDER BY seq",
                        (known,)):
                    line = bytes(line)
                    if _sha(line) != lsha:
                        raise LogUnavailable(f"row {seq} does not match its stored hash; nothing "
                                             f"was appended to the mirror.")
                    chunks.append(line)
                blob = b"".join(chunks)
                with lock_for(dest):
                    append_line(dest, blob, fsync=True, _locked=True)
                if h is not None:
                    h.update(blob)
                appended = len(chunks)
                size += len(blob)
            c.execute("COMMIT")
        finally:
            c.close()
        state_path.write_text(json.dumps({"seq": total, "bytes": size, "updated": now}),
                              encoding="utf-8")
        out = {"mode": "verified" if h is not None else "appended", "records": total,
               "appended": appended, "bytes": size, "dest": str(dest), "verified": h is not None}
        if h is not None:
            out["sha256"] = h.hexdigest()
        return out

    @staticmethod
    def _remove_db_files(db) -> None:
        for p in (Path(db), Path(str(db) + "-wal"), Path(str(db) + "-shm")):
            if p.exists():
                p.unlink()

    def import_jsonl(self, src) -> dict:
        """Build the database from a JSONL file and install it ONLY once its export is
        byte-identical to `src`. Every line must end in LF and be a JSON object or blank (a blank
        line is kept, uncounted, so the bytes survive). Refuses an existing database."""
        src = Path(src)
        if self.db_path.exists():
            raise LogUsage(f"{self.db_path} already exists",
                           "import builds a NEW database; move the existing one aside first")
        tmp = self.db_path.with_name(self.db_path.name + ".importing")
        self._remove_db_files(tmp)
        self.create(tmp)
        c = self.connect(tmp)
        src_hash, bad, n, prev = hashlib.sha256(), [], 0, GENESIS_CHAIN
        try:
            c.execute("BEGIN IMMEDIATE")
            with open(src, "rb") as fh:
                for n, raw in enumerate(fh, 1):
                    src_hash.update(raw)
                    rec = None
                    try:
                        _check_line(raw)
                        if raw.strip():
                            rec = json.loads(raw)
                            if not isinstance(rec, dict):
                                raise ValueError("not an object")
                    except (LogUsage, ValueError):
                        bad.append(n)
                        continue
                    prev = self._insert(c, n, prev, raw, rec)
            if bad:
                raise LogUsage(f"{len(bad)} line(s) of {src} are neither a JSON object nor blank, "
                               f"or lack a final LF: lines {bad[:10]}",
                               "every line is one JSON object (or blank) ending in LF")
            c.execute("UPDATE meta SET value=? WHERE key='head_seq'", (str(n),))
            c.execute("UPDATE meta SET value=? WHERE key='head_chain'", (prev,))
            c.execute("COMMIT")
            c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except BaseException:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            c.close()
            self._remove_db_files(tmp)               # a refused import leaves nothing behind
            raise
        c.close()
        probe_log = SqliteLog(tmp, self.columns, self.indexes, timeout=self.timeout)
        report = probe_log.verify()
        if report["problems"]:
            self._remove_db_files(tmp)
            raise LogUnavailable(f"import verification failed: {report['problems'][:3]}")
        probe = self.db_path.with_name(self.db_path.name + ".import-check.jsonl")
        try:
            exported = probe_log.export(probe)
        except BaseException:
            self._remove_db_files(tmp)
            raise
        finally:
            if probe.exists():
                probe.unlink()
        if exported["sha256"] != src_hash.hexdigest() or exported["records"] != n:
            self._remove_db_files(tmp)
            raise LogUnavailable(
                f"import refused: the export of the new database is not byte-identical to {src} "
                f"(source sha256 {src_hash.hexdigest()}, export {exported['sha256']}). Nothing "
                f"was installed.")
        os.replace(tmp, self.db_path)
        self._remove_db_files(tmp)
        return {"records": n, "source_sha256": src_hash.hexdigest(),
                "export_sha256": exported["sha256"], "byte_identical": True,
                "head": exported["head"], "db": str(self.db_path)}
