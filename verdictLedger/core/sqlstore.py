"""The ledger's SQLite backend: normalised storage, byte-identical JSONL export.

⭐⭐ WHY THIS EXISTS. Tim, 2026-12-03: "There's no way as much as my ram should be dedicated to what
these services are providing", then "the verdict ledger would be represented better by database
backend and only exported to json as needed".

    measured 2026-12-03 on the live stream (records.jsonl, sha256 e928bd2b...f1f1)
      records                33,877          file             996 MB
      subject entries     9,592,524          parsed in Python 3,362 MB (verdictLedger: 5.4 GB
      distinct (path, blob)  10,261                           committed; signApprove a second
      distinct subject SETS  20,223                           copy at 3.7 GB)
    prototype over the same bytes
      database               241 MB          in memory, sets shared: 212 MB
      export                 BYTE-IDENTICAL (sha256 equal, cmp clean, 33,877 row hashes equal)

Every record repeated its whole subject list, so the stream was almost entirely repetition. Here
each distinct subject dict is stored once (`atoms`), each distinct ordered list of them once
(`sets` + `set_members`), and a record keeps only its body and a set id.

⛔⛔ BYTE IDENTITY IS THE CONTRACT, NOT AN ASPIRATION. Tim, 2026-12-03: "not only do we have a bite
identical copy... But that we take validated backups at every step". So:
  · `import_jsonl` refuses any line that is not exactly `schema.serialise(json.loads(line))+LF`
    (all 33,877 live lines are), builds into a temporary file, EXPORTS that, and only renames it
    into place when the export's sha256 equals the source's.
  · every row stores `line_sha`, the sha256 of its exact JSONL line, and `export_jsonl` checks
    every rebuilt line against it, refusing to write anything on the first mismatch.
  · `insert_record` rebuilds the line from what it is about to store and refuses the append if
    it differs from `schema.serialise(record)`.

⚠ EMERGENCY EDITS ARE POSSIBLE AND NEVER SILENT. Tim, 2026-12-04: "Emergency Restoration should
still be possible with making edits inside of the database... Right??" Yes. The triggers below
refuse UPDATE and DELETE of content so no code path here and no agent rewrites history by
accident; they are a guard rail, not a lock. The procedure:

    1. stop verdictLedger and signApprove
    2. sqlite3 records.jsonl.sqlite3  ->  DROP TRIGGER records_no_content_update;
    3. UPDATE records SET body = ... WHERE seq = N;   (body is canonical JSON text)
       ⚠ an atom (one subject dict) is SHARED by every record that names it. To change one
       record's subjects, insert a new atom/set and point that record's subject_set at it;
       editing the atom changes every record that shares it.
    4. recreate the trigger (`SCHEMA` below holds its text), start the servers
    5. `verify_integrity` now reports MODIFIED and names the rows; the breach is recorded and
       stays until a person runs `python -m core.cli integrity-ack --who .. --reason ..`, which
       re-stamps every hash (row, set, atom, chain, export line) over the edited content.

Detection is structural and cheap (measured 0.75 s on the full live data): every atom's sha256,
every set's digest over its ordered member ids, every record's row hash over (body, set digest),
the chain over row hashes, and the head stamped in `meta` (which is what catches a deleted tail).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from core import schema
from core.errors import Unavailable, UsageError

SCHEMA_VERSION = "1"
GENESIS_CHAIN = "0" * 64
MAX_REPORTED = 20               # problems listed in a report; the total is always counted

_GUARD = ("verdictLedger is append-only: content is never updated or deleted by the server. "
          "For an emergency restoration see core/sqlstore.py EMERGENCY EDITS")

SCHEMA = f"""
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE atoms (id INTEGER PRIMARY KEY, body TEXT NOT NULL UNIQUE, sha TEXT NOT NULL);
CREATE TABLE sets (id INTEGER PRIMARY KEY, digest TEXT NOT NULL, n INTEGER NOT NULL);
CREATE INDEX sets_digest ON sets(digest);
CREATE TABLE set_members (set_id INTEGER NOT NULL REFERENCES sets(id), ord INTEGER NOT NULL,
                          atom_id INTEGER NOT NULL REFERENCES atoms(id),
                          PRIMARY KEY (set_id, ord)) WITHOUT ROWID;
CREATE TABLE records (seq INTEGER PRIMARY KEY, body TEXT NOT NULL,
                      subject_set INTEGER REFERENCES sets(id),
                      line_sha TEXT NOT NULL, row_sha TEXT NOT NULL, chain TEXT NOT NULL);
CREATE TRIGGER records_no_content_update BEFORE UPDATE OF seq, body, subject_set ON records
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER records_no_delete BEFORE DELETE ON records
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER atoms_no_content_update BEFORE UPDATE OF id, body ON atoms
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER atoms_no_delete BEFORE DELETE ON atoms
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER sets_no_id_update BEFORE UPDATE OF id ON sets
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER sets_no_delete BEFORE DELETE ON sets
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER set_members_no_update BEFORE UPDATE ON set_members
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
CREATE TRIGGER set_members_no_delete BEFORE DELETE ON set_members
  BEGIN SELECT RAISE(ABORT, '{_GUARD}'); END;
"""


# -- hashing -------------------------------------------------------------------------------------

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def set_digest(atom_ids: Iterable[int]) -> str:
    """Over the ORDERED member ids. Atom content is covered by each atom's own `sha`."""
    return _sha(",".join(str(a) for a in atom_ids))


def row_sha(body: str, digest: Optional[str]) -> str:
    """`-` stands for "no subject set" and cannot collide with a hex digest."""
    return _sha(body + "\x00" + (digest if digest is not None else "-"))


def chain_next(prev_chain: str, rsha: str) -> str:
    return _sha(prev_chain + rsha)


# -- read-only shared values ---------------------------------------------------------------------

def _read_only(*_a, **_k):
    raise TypeError(
        "ledger records share their subject lists and subject dicts between records (that sharing "
        "is what keeps the ledger out of gigabytes of RAM), so they are read-only: copy first, "
        "list(x) or dict(x), and change the copy")


class FrozenList(list):
    """A list every record with the same subject set SHARES. Mutation raises: a silent in-place
    change would rewrite the subjects of every record holding this object."""
    __slots__ = ()
    append = extend = insert = remove = pop = clear = sort = reverse = _read_only
    __setitem__ = __delitem__ = __iadd__ = __imul__ = _read_only

    def __copy__(self):
        return list(self)

    def __deepcopy__(self, memo):
        import copy
        return [copy.deepcopy(x, memo) for x in self]

    def __reduce_ex__(self, protocol):
        return (list, (list(self),))


class FrozenDict(dict):
    """One subject (an atom), shared by every record that names it. Mutation raises."""
    __slots__ = ()
    __setitem__ = __delitem__ = clear = pop = popitem = setdefault = update = _read_only
    __ior__ = _read_only

    def __copy__(self):
        return dict(self)

    def __deepcopy__(self, memo):
        import copy
        return {k: copy.deepcopy(v, memo) for k, v in self.items()}

    def __reduce_ex__(self, protocol):
        return (dict, (dict(self),))


# -- splitting and rebuilding a record -----------------------------------------------------------

def split(record: dict):
    """(body text, [atom text] or None). Subjects are split out only when they are a list of
    dicts; anything else stays inside the body untouched, so it still round-trips."""
    subj = record.get("subjects")
    if "subjects" in record and isinstance(subj, list) and all(isinstance(s, dict) for s in subj):
        rest = {k: v for k, v in record.items() if k != "subjects"}
        return schema.serialise(rest), [schema.serialise(s) for s in subj]
    return schema.serialise(record), None


def rebuild_line(body: str, subjects) -> str:
    """The exact JSONL line (with LF) for a body and its subjects (parsed dicts, or None)."""
    if subjects is None:
        return body + "\n"
    r = json.loads(body)
    r["subjects"] = subjects
    return schema.serialise(r) + "\n"


# -- connections and schema ----------------------------------------------------------------------

def connect(path, *, readonly: bool = False, timeout: float = 30.0) -> sqlite3.Connection:
    """Autocommit connection (transactions are explicit). ⚠ synchronous=FULL: an accepted verdict
    must survive a power cut, which is the same promise the JSONL writer kept with fsync."""
    if readonly:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        c = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None,
                            check_same_thread=False)
    else:
        c = sqlite3.connect(str(path), timeout=timeout, isolation_level=None,
                            check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=FULL")
        c.execute("PRAGMA journal_size_limit=67108864")
    c.execute("PRAGMA foreign_keys=ON")
    return c


def create(path) -> None:
    """A new, EMPTY ledger database. Refuses to touch an existing file."""
    path = Path(path)
    if path.exists():
        raise UsageError(f"{path} already exists",
                         "create() only makes a new, empty database; never re-run it over one")
    path.parent.mkdir(parents=True, exist_ok=True)
    c = connect(path)
    try:
        c.executescript(SCHEMA)
        c.executemany("INSERT INTO meta VALUES (?,?)", [
            ("schema_version", SCHEMA_VERSION), ("head_seq", "0"), ("head_chain", GENESIS_CHAIN)])
    finally:
        c.close()


def meta(c) -> dict:
    return dict(c.execute("SELECT k, v FROM meta"))


def head(c):
    """(seq, chain) of the last record, or (0, GENESIS_CHAIN)."""
    row = c.execute("SELECT seq, chain FROM records ORDER BY seq DESC LIMIT 1").fetchone()
    return (row[0], row[1]) if row else (0, GENESIS_CHAIN)


# -- writing -------------------------------------------------------------------------------------

def _atom_id(c, text: str) -> int:
    row = c.execute("SELECT id FROM atoms WHERE body = ?", (text,)).fetchone()
    if row:
        return row[0]
    return c.execute("INSERT INTO atoms (body, sha) VALUES (?, ?)", (text, _sha(text))).lastrowid


def _set_id(c, ids: list):
    digest = set_digest(ids)
    row = c.execute("SELECT id FROM sets WHERE digest = ? AND n = ? ORDER BY id LIMIT 1",
                    (digest, len(ids))).fetchone()
    if row:
        return row[0], digest
    sid = c.execute("INSERT INTO sets (digest, n) VALUES (?, ?)", (digest, len(ids))).lastrowid
    c.executemany("INSERT INTO set_members VALUES (?,?,?)",
                  [(sid, k, a) for k, a in enumerate(ids)])
    return sid, digest


def insert_record(c, record: dict, line: str) -> dict:
    """Store one record INSIDE the caller's write transaction. `line` is exactly what the JSONL
    stream would have carried (`schema.serialise(record) + "\\n"`). Refuses rather than store
    anything that would not export back to exactly that line."""
    body, atoms = split(record)
    rebuilt = rebuild_line(body, None if atoms is None else [json.loads(a) for a in atoms])
    if rebuilt != line:
        raise Unavailable(
            "this record would not export back byte-identically from the database, so it was "
            "NOT appended. Nothing was written. This is a defect in the backend, not in the "
            "record: report it with the record attached.")
    sid = digest = None
    if atoms is not None:
        sid, digest = _set_id(c, [_atom_id(c, a) for a in atoms])
    prev = head(c)
    seq, rsha = prev[0] + 1, row_sha(body, digest)
    chain = chain_next(prev[1], rsha)
    c.execute("INSERT INTO records VALUES (?,?,?,?,?,?)",
              (seq, body, sid, _sha(line), rsha, chain))
    c.execute("UPDATE meta SET v = ? WHERE k = 'head_seq'", (str(seq),))
    c.execute("UPDATE meta SET v = ? WHERE k = 'head_chain'", (chain,))
    return {"seq": seq, "chain": chain, "prev": prev}


# -- verification --------------------------------------------------------------------------------

def _member_ids(c) -> dict:
    out = {}
    for sid, ids in c.execute(
            "SELECT set_id, group_concat(atom_id, ',') FROM "
            "(SELECT set_id, atom_id FROM set_members ORDER BY set_id, ord) GROUP BY set_id"):
        out[sid] = ids
    return out


def verify(c) -> dict:
    """Structural verification of everything, inside the caller's read transaction.

    Returns {problems: [first MAX_REPORTED], problem_count, records, head: [seq, chain],
    stamped_head: [seq, chain]}. An empty `problems` means every stored hash matches its
    content, the chain is unbroken, and the stamped head is the last row."""
    problems: list = []
    count = 0

    def bad(item):
        nonlocal count
        count += 1
        if len(problems) < MAX_REPORTED:
            problems.append(item)

    for aid, body, sha in c.execute("SELECT id, body, sha FROM atoms"):
        if _sha(body) != sha:
            bad({"table": "atoms", "id": aid, "what": "content does not match its stored sha256"})
    members = _member_ids(c)
    digests = {}
    for sid, digest, n in c.execute("SELECT id, digest, n FROM sets"):
        ids = members.get(sid, "")
        got_n = 0 if not ids else ids.count(",") + 1
        if _sha(ids) != digest or got_n != n:
            bad({"table": "sets", "id": sid, "what": "members do not match the stored digest"})
        digests[sid] = digest
    orphans = c.execute("SELECT count(*) FROM set_members m LEFT JOIN atoms a "
                        "ON a.id = m.atom_id WHERE a.id IS NULL").fetchone()[0]
    if orphans:
        bad({"table": "set_members", "what": f"{orphans} member(s) name an atom that is gone"})
    prev_seq, prev_chain, n = 0, GENESIS_CHAIN, 0
    for seq, body, sid, rsha, chain in c.execute(
            "SELECT seq, body, subject_set, row_sha, chain FROM records ORDER BY seq"):
        n += 1
        if seq != prev_seq + 1:
            bad({"table": "records", "seq": seq,
                 "what": f"sequence jumps from {prev_seq} to {seq}: rows are missing"})
        digest = None
        if sid is not None:
            digest = digests.get(sid)
            if digest is None:
                bad({"table": "records", "seq": seq, "what": f"names subject set {sid}, which is gone"})
        if row_sha(body, digest) != rsha:
            bad({"table": "records", "seq": seq, "what": "content does not match its row hash"})
        if chain_next(prev_chain, rsha) != chain:
            bad({"table": "records", "seq": seq, "what": "hash chain broken at this row"})
        prev_seq, prev_chain = seq, chain
    m = meta(c)
    stamped = [int(m.get("head_seq", -1)), m.get("head_chain")]
    if stamped != [prev_seq, prev_chain]:
        bad({"table": "meta", "what": f"stamped head is seq {stamped[0]} but the last row is seq "
                                      f"{prev_seq}: rows were removed or added outside the server"})
    return {"problems": problems, "problem_count": count, "records": n,
            "head": [prev_seq, prev_chain], "stamped_head": stamped}


def restamp(c) -> dict:
    """Recompute EVERY stored hash from current content, inside the caller's write transaction.
    Only `acknowledge_breaches` calls this: after a person has accepted an emergency edit."""
    for aid, body in c.execute("SELECT id, body FROM atoms").fetchall():
        c.execute("UPDATE atoms SET sha = ? WHERE id = ?", (_sha(body), aid))
    members = _member_ids(c)
    atoms = {aid: json.loads(b) for aid, b in c.execute("SELECT id, body FROM atoms")}
    digests, lists = {}, {}
    for (sid,) in c.execute("SELECT id FROM sets").fetchall():
        ids = members.get(sid, "")
        id_list = [int(x) for x in ids.split(",")] if ids else []
        digests[sid] = _sha(ids)
        lists[sid] = [atoms[a] for a in id_list]
        c.execute("UPDATE sets SET digest = ?, n = ? WHERE id = ?", (digests[sid], len(id_list), sid))
    prev = GENESIS_CHAIN
    seq = 0
    for seq, body, sid in c.execute(
            "SELECT seq, body, subject_set FROM records ORDER BY seq").fetchall():
        digest = digests.get(sid) if sid is not None else None
        line = rebuild_line(body, lists.get(sid) if sid is not None else None)
        rsha = row_sha(body, digest)
        prev = chain_next(prev, rsha)
        c.execute("UPDATE records SET line_sha = ?, row_sha = ?, chain = ? WHERE seq = ?",
                  (_sha(line), rsha, prev, seq))
    c.execute("UPDATE meta SET v = ? WHERE k = 'head_seq'", (str(seq),))
    c.execute("UPDATE meta SET v = ? WHERE k = 'head_chain'", (prev,))
    return {"records": seq, "head": [seq, prev]}


# -- export and import ---------------------------------------------------------------------------

def export_jsonl(db_path, dest) -> dict:
    """Write the JSONL stream the database holds to `dest`, atomically.

    Every rebuilt line is checked against its stored `line_sha` and the chain is re-walked; the
    first disagreement raises and `dest` is left exactly as it was."""
    db_path, dest = Path(db_path), Path(dest)
    if not db_path.exists():
        raise Unavailable(f"no ledger database at {db_path}")
    c = connect(db_path, readonly=True)
    tmp = dest.with_name(dest.name + ".exporting")
    try:
        c.execute("BEGIN")
        atoms = {aid: json.loads(b) for aid, b in c.execute("SELECT id, body FROM atoms")}
        lists: dict = {}
        for sid, aid in c.execute("SELECT set_id, atom_id FROM set_members ORDER BY set_id, ord"):
            lists.setdefault(sid, []).append(atoms[aid])
        h = hashlib.sha256()
        n = size = 0
        prev_chain = GENESIS_CHAIN
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as fo:
            for seq, body, sid, lsha, rsha, chain in c.execute(
                    "SELECT seq, body, subject_set, line_sha, row_sha, chain FROM records "
                    "ORDER BY seq"):
                line = rebuild_line(body, lists.get(sid, []) if sid is not None else None)
                data = line.encode("utf-8")
                if hashlib.sha256(data).hexdigest() != lsha:
                    raise Unavailable(
                        f"export refused: row {seq} does not rebuild to the line it was stored "
                        f"as. {dest} was not changed. Run verify_integrity; if this follows an "
                        f"emergency edit, it must be acknowledged (integrity-ack) first.")
                if chain_next(prev_chain, rsha) != chain or seq != n + 1:
                    raise Unavailable(f"export refused: hash chain broken at row {seq}. "
                                      f"{dest} was not changed.")
                prev_chain = chain
                fo.write(data)
                h.update(data)
                n += 1
                size += len(data)
            fo.flush()
            os.fsync(fo.fileno())
        m = meta(c)
        if [int(m["head_seq"]), m["head_chain"]] != [n, prev_chain]:
            raise Unavailable(f"export refused: the stamped head is seq {m['head_seq']} but the "
                              f"database holds {n} rows. {dest} was not changed.")
        c.execute("COMMIT")
        os.replace(tmp, dest)
    finally:
        c.close()
        if tmp.exists():
            tmp.unlink()
    return {"records": n, "bytes": size, "sha256": h.hexdigest(),
            "head": [n, prev_chain], "dest": str(dest)}


# -- the side mirror -----------------------------------------------------------------------------
#
# ⭐⭐ Tim, 2026-12-04: "My goal here is to have the database itself being the eventual and goal..
# the concurrent writer to the json should just be spun into a separate process and drop those
# files concurrently to the side... That way we have a copy available for reference in a month's
# time. If we find out there's a problem. The goal is not to make the json back into the source of
# Truth."
#
# So the mirror is a REFERENCE, never an input: nothing reads it back into the ledger. It is kept
# current by a separate short-lived process (the supervisor runs `core.cli db-mirror` every minute),
# never by the servers' write path. Its one rule is that it only ever GROWS: bytes already in it are
# never rewritten. If the database stops agreeing with what the mirror recorded -- an emergency
# edit, a lost row, a bug -- the mirror refuses and names the first line that differs. That
# disagreement is the whole point of keeping it.

def _mirror_state_path(dest: Path) -> Path:
    return Path(str(dest) + ".mirror.json")


def _last_line(path: Path, size: int) -> bytes:
    """The final line of `path` (with its LF), read backwards in 1 MB steps."""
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


def _subject_lists(c, sids=None) -> dict:
    """set id -> [parsed subject dict], for `sids` (or every set)."""
    atoms = {aid: json.loads(b) for aid, b in c.execute("SELECT id, body FROM atoms")}
    out: dict = {}
    if sids is None:
        # ⚠ EVERY set, members or not: an EMPTY subject list is a set with no member rows, and
        # leaving it out rebuilt `"subjects":[]` as an absent key (measured 2026-12-04, found by
        # the cutover-shaped test). `export_jsonl` had it right with `.get(sid, [])`.
        sids = [r[0] for r in c.execute("SELECT id FROM sets")]
        rows = c.execute("SELECT set_id, atom_id FROM set_members ORDER BY set_id, ord")
    else:
        sids = sorted(set(sids))
        if not sids:
            return out
        q = ",".join("?" * len(sids))
        rows = c.execute(f"SELECT set_id, atom_id FROM set_members WHERE set_id IN ({q}) "
                         f"ORDER BY set_id, ord", sids)
    for sid, aid in rows:
        out.setdefault(sid, []).append(atoms[aid])
    for sid in (sids or []):
        out.setdefault(sid, [])
    return out


def mirror_jsonl(db_path, dest, *, verify: bool = False, lock_seconds: float = 60.0) -> dict:
    """Bring the side mirror up to date with the database, append-only.

    · no mirror yet: it is written in full (`export_jsonl`, every line checked).
    · otherwise the mirror must be an exact prefix of the database. The cheap check (every run):
      its size equals what the last run recorded and its last line's sha256 is the database's
      `line_sha` for that row. If that fails, or `verify`, every mirror line is compared byte for
      byte with the database row REBUILT from its content.
    · then only the missing rows are appended, each rebuilt line checked against `line_sha`.

    Refuses, leaving the mirror untouched, when the mirror is not a prefix (it names the first
    differing line) or is longer than the database. With `verify`, returns the sha256 of the
    whole mirror, which is what a backup must carry."""
    from mcpcommon.appendlog import append_line, cross_process_lock, lock_for
    db_path, dest = Path(db_path), Path(dest)
    if not db_path.exists():
        raise Unavailable(f"no ledger database at {db_path}")
    state_path = _mirror_state_path(dest)
    now = datetime.now(timezone.utc).isoformat()
    if not dest.exists():
        rep = export_jsonl(db_path, dest)
        state_path.write_text(json.dumps({"seq": rep["records"], "bytes": rep["bytes"],
                                          "updated": now}), encoding="utf-8")
        return {"mode": "created", "records": rep["records"], "appended": rep["records"],
                "bytes": rep["bytes"], "sha256": rep["sha256"], "dest": str(dest),
                "verified": True}
    with cross_process_lock(dest, lock_seconds):
        c = connect(db_path, readonly=True)
        try:
            c.execute("BEGIN")
            total = c.execute("SELECT count(*) FROM records").fetchone()[0]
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
                    row = c.execute("SELECT line_sha FROM records WHERE seq = ?",
                                    (st["seq"],)).fetchone()
                    if row and hashlib.sha256(_last_line(dest, size)).hexdigest() == row[0]:
                        known = st["seq"]
            h = None
            if known is None:
                # the full check: every mirror line against its row, rebuilt from content
                lists = _subject_lists(c)
                h = hashlib.sha256()
                rows = c.execute("SELECT seq, body, subject_set, line_sha FROM records "
                                 "ORDER BY seq")
                known = 0
                with open(dest, "rb") as fh:
                    for raw in fh:
                        h.update(raw)
                        row = next(rows, None)
                        if row is None:
                            raise Unavailable(
                                f"the mirror {dest} has more lines than the database has rows "
                                f"({total}): the database lost rows the mirror recorded, or the "
                                f"mirror belongs to another database. The mirror was not changed.")
                        seq, body, sid, lsha = row
                        line = rebuild_line(body, lists.get(sid) if sid is not None else None)
                        if raw != line.encode("utf-8") or hashlib.sha256(raw).hexdigest() != lsha:
                            raise Unavailable(
                                f"the mirror {dest} differs from the database at line {seq}: the "
                                f"database no longer holds what was recorded there (an emergency "
                                f"edit, or damage). The mirror was not changed; it is the record "
                                f"of what was. Compare line {seq} with get() for that record.")
                        known = seq
            appended = 0
            if known < total:
                tail = c.execute("SELECT seq, body, subject_set, line_sha FROM records "
                                 "WHERE seq > ? ORDER BY seq", (known,)).fetchall()
                lists = _subject_lists(c, [r[2] for r in tail if r[2] is not None])
                chunks = []
                for seq, body, sid, lsha in tail:
                    data = rebuild_line(body, lists.get(sid) if sid is not None else None
                                        ).encode("utf-8")
                    if hashlib.sha256(data).hexdigest() != lsha:
                        raise Unavailable(
                            f"row {seq} does not rebuild to the line it was stored as; nothing "
                            f"was appended to the mirror. Run verify_integrity.")
                    chunks.append(data)
                blob = b"".join(chunks)
                # every line checked BEFORE any is written, then one write through the fleet's
                # append gate (tests/test_one_append_path.py), fsynced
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


def _remove_db_files(db) -> None:
    """A database file and its WAL sidecars. ⚠ A READ-ONLY connection (the export check) leaves
    -wal/-shm behind and cannot remove them; measured 2026-12-04 as litter beside a refused
    import."""
    for p in (Path(db), Path(str(db) + "-wal"), Path(str(db) + "-shm")):
        if p.exists():
            p.unlink()


def import_jsonl(src, db_path) -> dict:
    """Build a database from a JSONL stream, and install it ONLY once its export is
    byte-identical to `src`.

    Refuses: an existing database; any line that is not canonical (not exactly
    `schema.serialise(json.loads(line)) + LF`), because those cannot be guaranteed to come back
    byte-identical; and any export whose sha256 differs from the source's."""
    src, db_path = Path(src), Path(db_path)
    if db_path.exists():
        raise UsageError(f"{db_path} already exists",
                         "import builds a NEW database; move the existing one aside first")
    tmp = db_path.with_name(db_path.name + ".importing")
    _remove_db_files(tmp)
    create(tmp)
    c = connect(tmp)
    src_hash = hashlib.sha256()
    noncanonical: list = []
    n = 0
    try:
        c.execute("BEGIN IMMEDIATE")
        with open(src, "rb") as fh:
            for n, raw in enumerate(fh, 1):
                src_hash.update(raw)
                try:
                    line = raw.decode("utf-8")
                    record = json.loads(line)
                    ok = (line.endswith("\n") and isinstance(record, dict)
                          and schema.serialise(record) + "\n" == line)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    ok = False
                if not ok:
                    noncanonical.append(n)
                    continue
                insert_record(c, record, line)
        if noncanonical:
            c.execute("ROLLBACK")
            raise UsageError(
                f"{len(noncanonical)} line(s) of {src} are not in canonical form, so a "
                f"byte-identical export cannot be guaranteed: lines {noncanonical[:10]}",
                "every line must be exactly schema.serialise(record) followed by LF")
        c.execute("COMMIT")
        report = verify(c)
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except BaseException:
        c.close()
        _remove_db_files(tmp)          # a refused import leaves nothing behind
        raise
    c.close()
    if report["problems"]:
        _remove_db_files(tmp)
        raise Unavailable(f"import verification failed: {report['problems'][:3]}")
    probe = db_path.with_name(db_path.name + ".import-check.jsonl")
    try:
        exported = export_jsonl(tmp, probe)
    finally:
        if probe.exists():
            probe.unlink()
    if exported["sha256"] != src_hash.hexdigest() or exported["records"] != n:
        _remove_db_files(tmp)
        raise Unavailable(
            f"import refused: the export of the new database is not byte-identical to {src} "
            f"(source sha256 {src_hash.hexdigest()}, export {exported['sha256']}). Nothing "
            f"was installed.")
    os.replace(tmp, db_path)
    _remove_db_files(tmp)          # the checkpointed -wal/-shm left by the read-only export
    return {"records": n, "source_sha256": src_hash.hexdigest(),
            "export_sha256": exported["sha256"], "byte_identical": True,
            "head": exported["head"], "db": str(db_path),
            "db_bytes": db_path.stat().st_size}
