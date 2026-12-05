"""The audit log on SQLite (GITROBOT_AUDIT_BACKEND=sqlite): byte identity, parity with the JSONL
reader, append-only enforcement, verification, the side mirror, and the backend refusals.

⭐ Why: measured 2026-12-04, the server held 2,735 MB because every status/history/explain call
parsed the whole 96.6 MB log. Tim chose to move it to SQLite (mcpcommon/sqlitelog.py). The same
conditions as the ledger cutover that morning: a byte-identical copy, verified at every step.
"""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import threading

import pytest

from core.audit import INDEX_COLUMNS, INDEXES, AuditLog
from core.errors import ConfigError
from mcpcommon.sqlitelog import LogUnavailable, LogUsage, SqliteLog


def _sha(p) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _log(path) -> SqliteLog:
    return SqliteLog(str(path) + ".sqlite3", INDEX_COLUMNS, INDEXES)


def _row(i, op="commit", decision="allowed", **kw) -> dict:
    return {"ts": f"2026-12-04T00:00:{i:02d}+00:00", "actor": "test", "op": op, "args": {"i": i},
            "decision": decision, "repo": "r", "head": kw.pop("head", f"h{i % 3}"),
            "branch": "b", "tree": None, "gates": [], "reason": None,
            "detail": kw.pop("detail", None), "alternative": None,
            "run_id": kw.pop("run_id", None), "pid": 1, "refusal_class": None, **kw}


def _historic(path, n=40) -> bytes:
    """A log shaped like the live one: CRLF rows (written before 2026-11-11), LF rows after, and
    one blank CRLF line (live line 12602), non-ASCII, and refusal details."""
    out = []
    for i in range(n):
        r = _row(i, op=random.Random(i).choice(["commit", "push", "merge", "preflight"]),
                 decision=random.Random(i + 1).choice(["started", "allowed", "refused", "failed"]),
                 run_id=f"run{i // 2}", head=(None if i % 7 == 0 else f"h{i % 3}"),
                 detail=(f"[rid{i}] refused — ⚠ no" if i % 5 == 0 else None))
        eol = b"\r\n" if i < n // 2 else b"\n"
        out.append(json.dumps(r, ensure_ascii=False).encode("utf-8") + eol)
        if i == 7:
            out.append(b"\r\n")
    data = b"".join(out)
    path.write_bytes(data)
    return data


# -- import and export -----------------------------------------------------------------------

def test_import_is_byte_identical_including_crlf_and_blank_lines(tmp_path):
    src = tmp_path / "git_ops.jsonl"
    _historic(src)
    rep = _log(src).import_jsonl(src)
    assert rep["byte_identical"] and rep["records"] == 41
    out = tmp_path / "out.jsonl"
    exp = _log(src).export(out)
    assert out.read_bytes() == src.read_bytes()
    assert exp["sha256"] == _sha(src)


def test_import_refuses_a_non_json_line_and_leaves_nothing(tmp_path):
    src = tmp_path / "git_ops.jsonl"
    _historic(src)
    with open(src, "ab") as fh:  # appendlog: test fixture builds a damaged file
        fh.write(b"}}\r\n")          # the 2026-11-11 fragment
    with pytest.raises(LogUsage, match="line"):
        _log(src).import_jsonl(src)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["git_ops.jsonl"]


def test_import_refuses_a_final_line_without_lf(tmp_path):
    src = tmp_path / "git_ops.jsonl"
    src.write_bytes(json.dumps(_row(1)).encode() + b"\n" + json.dumps(_row(2)).encode())
    with pytest.raises(LogUsage):
        _log(src).import_jsonl(src)
    assert not (tmp_path / "git_ops.jsonl.sqlite3").exists()


def test_import_refuses_an_existing_database(tmp_path):
    src = tmp_path / "git_ops.jsonl"
    _historic(src)
    _log(src).import_jsonl(src)
    before = _sha(tmp_path / "git_ops.jsonl.sqlite3")
    with pytest.raises(LogUsage, match="already exists"):
        _log(src).import_jsonl(src)
    assert _sha(tmp_path / "git_ops.jsonl.sqlite3") == before


def test_import_refused_when_the_export_would_differ(tmp_path, monkeypatch):
    """The install condition is the export comparison itself, not the line checks before it."""
    src = tmp_path / "git_ops.jsonl"
    _historic(src)
    real = SqliteLog.export

    def lossy(self, dest):
        rep = real(self, dest)
        rep["sha256"] = "0" * 64
        return rep

    monkeypatch.setattr(SqliteLog, "export", lossy)
    with pytest.raises(LogUnavailable, match="not byte-identical"):
        _log(src).import_jsonl(src)
    assert not (tmp_path / "git_ops.jsonl.sqlite3").exists()


# -- parity with the JSONL reader ------------------------------------------------------------

QUERIES = [
    ("count", lambda a: a.count()),
    ("count op", lambda a: a.count({"op": "merge"})),
    ("count op+decision", lambda a: a.count({"op": "push", "decision": "started"})),
    ("count head None", lambda a: a.count({"head": None})),
    ("last commit started", lambda a: a.last_where(op="commit", decision="started")),
    ("last with unindexed field", lambda a: a.last_where(op="push", branch="b")),
    ("last by head", lambda a: a.last_where(op="commit", head="h1")),
    ("run rows forward", lambda a: list(a.rows({"run_id": "run3"}))),
    ("run rows reverse", lambda a: list(a.rows({"run_id": "run3"}, reverse=True))),
    ("last 5", lambda a: a.read(limit=5)),
    ("all", lambda a: a.read()),
    ("refusal key", lambda a: list(a.rows({"refusal_key": "rid10"}, reverse=True))),
    ("first 3 merges", lambda a: list(a.rows({"op": "merge"}, limit=3))),
    ("missing", lambda a: a.last_where(op="nope")),
]


@pytest.mark.parametrize("name,q", QUERIES, ids=[n for n, _ in QUERIES])
def test_every_reader_answers_the_same_on_both_backends(tmp_path, name, q):
    (tmp_path / "j").mkdir()
    (tmp_path / "s").mkdir()
    jp, sp = tmp_path / "j" / "git_ops.jsonl", tmp_path / "s" / "git_ops.jsonl"
    _historic(jp, n=60)
    sp.write_bytes(jp.read_bytes())
    _log(sp).import_jsonl(sp)
    J, S = AuditLog(jp, backend="jsonl"), AuditLog(sp, backend="sqlite")
    got = q(J)
    assert got == q(S)
    # ⛔ A FLOOR, because two empty answers agree. Measured 2026-12-04: the refusal-key query
    # returned [] on both backends and this test passed over a broken `explain`.
    if name != "missing":
        assert got not in (None, [], 0), f"{name} answered empty on both sides"
    else:
        assert got is None
    assert len(J.read()) == 60       # the blank line is not a record on either side


def test_appends_then_reads_agree_on_both_backends(tmp_path):
    (tmp_path / "j").mkdir()
    (tmp_path / "s").mkdir()
    J = AuditLog(tmp_path / "j" / "git_ops.jsonl", backend="jsonl")
    S = AuditLog(tmp_path / "s" / "git_ops.jsonl", backend="sqlite")
    for i in range(30):
        kw = dict(actor="t", op=["commit", "push"][i % 2], args={"i": i},
                  decision=["started", "allowed"][i % 3 == 0], run_id=f"r{i // 2}",
                  detail=f"[x{i}] y" if i % 4 == 0 else None, head=f"h{i % 2}")
        J.append(**kw)
        S.append(**kw)
    strip = lambda rows: [{k: v for k, v in r.items() if k not in ("ts", "pid")} for r in rows]
    assert strip(J.read()) == strip(S.read())
    assert J.count({"op": "push"}) == S.count({"op": "push"}) == 15
    assert strip([J.last_where(op="commit", decision="started")]) == \
        strip([S.last_where(op="commit", decision="started")])
    assert _log(tmp_path / "s" / "git_ops.jsonl").verify()["problems"] == []
    assert not (tmp_path / "s" / "git_ops.jsonl").exists()      # the server never writes the mirror


# -- the backend refusals --------------------------------------------------------------------

def test_jsonl_backend_refuses_when_a_database_exists(tmp_path):
    p = tmp_path / "git_ops.jsonl"
    AuditLog(p, backend="sqlite").append(actor="t", op="commit", args={}, decision="allowed")
    a = AuditLog(p, backend="jsonl")
    with pytest.raises(ConfigError, match="database is the log"):
        a.append(actor="t", op="commit", args={}, decision="allowed")
    with pytest.raises(ConfigError):
        a.last_where(op="commit")
    assert not p.exists()


def test_sqlite_backend_refuses_history_it_has_not_imported(tmp_path):
    p = tmp_path / "git_ops.jsonl"
    AuditLog(p, backend="jsonl").append(actor="t", op="commit", args={}, decision="allowed")
    a = AuditLog(p, backend="sqlite")
    with pytest.raises(ConfigError, match="audit-db-import"):
        a.append(actor="t", op="commit", args={}, decision="allowed")
    with pytest.raises(ConfigError, match="audit-db-import"):
        a.count()
    assert not (tmp_path / "git_ops.jsonl.sqlite3").exists()


def test_sqlite_backend_starts_empty_lazily(tmp_path):
    p = tmp_path / "git_ops.jsonl"
    a = AuditLog(p, backend="sqlite")
    assert a.count() == 0 and a.last_where(op="x") is None and a.read() == []
    assert not (tmp_path / "git_ops.jsonl.sqlite3").exists()      # reading creates nothing
    a.append(actor="t", op="commit", args={}, decision="allowed")
    assert a.count() == 1


def test_unknown_backend_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError):
        AuditLog(tmp_path / "x.jsonl", backend="postgres")


def test_the_engine_reads_the_backend_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GITROBOT_AUDIT_BACKEND", "sqlite")
    assert AuditLog(tmp_path / "x.jsonl").backend == "sqlite"
    monkeypatch.delenv("GITROBOT_AUDIT_BACKEND")
    assert AuditLog(tmp_path / "x.jsonl").backend == "jsonl"


# -- append-only and verification ------------------------------------------------------------

@pytest.fixture
def imported(tmp_path):
    src = tmp_path / "git_ops.jsonl"
    _historic(src)
    _log(src).import_jsonl(src)
    return src


def _raw(src):
    return sqlite3.connect(str(src) + ".sqlite3", isolation_level=None)


def test_rows_cannot_be_updated_or_deleted(imported):
    c = _raw(imported)
    for sql in ("UPDATE lines SET line = x'7b7d0a' WHERE seq = 3",
                "DELETE FROM lines WHERE seq = 3", "DELETE FROM meta"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            c.execute(sql)
    assert _log(imported).verify()["problems"] == []


def _edit(src, sql, params=()):
    c = _raw(src)
    c.execute("BEGIN")
    c.execute("DROP TRIGGER lines_no_update")
    c.execute(sql, params)
    c.execute("CREATE TRIGGER lines_no_update BEFORE UPDATE ON lines BEGIN SELECT "
              "RAISE(ABORT, 'append-only log: rows are never changed'); END")
    c.execute("COMMIT")


def test_verify_finds_edited_bytes(imported):
    line = json.dumps(_row(99)).encode() + b"\n"
    _edit(imported, "UPDATE lines SET line = ? WHERE seq = 4", (line,))
    probs = [p["problem"] for p in _log(imported).verify()["problems"]]
    assert "line bytes do not match line_sha" in probs


def test_verify_finds_an_index_column_that_disagrees_with_its_line(imported):
    seq = _raw(imported).execute(
        "SELECT min(seq) FROM lines WHERE parsed = 1 AND c_op != 'forged'").fetchone()[0]
    _edit(imported, "UPDATE lines SET c_op = 'forged' WHERE seq = ?", (seq,))
    probs = _log(imported).verify()["problems"]
    assert [(p["seq"], p["problem"]) for p in probs] == \
        [(seq, "index columns disagree with the line")]
    # and the reader never answers from the forged column alone
    assert AuditLog(imported, backend="sqlite").last_where(op="forged") is None


def test_verify_finds_a_broken_chain_and_a_wrong_head(imported):
    _edit(imported, "UPDATE lines SET chain = ? WHERE seq = 5", ("f" * 64,))
    c = _raw(imported)
    c.execute("UPDATE meta SET value = '3' WHERE key = 'head_seq'")
    probs = [p["problem"] for p in _log(imported).verify()["problems"]]
    assert "hash chain broken" in probs
    assert any(p.startswith("stamped head") for p in probs)


def test_restamp_after_a_deliberate_edit_and_the_mirror_still_remembers(imported, tmp_path):
    log = _log(imported)
    mirror = tmp_path / "mirror.jsonl"
    log.mirror(mirror)
    line = json.dumps(_row(99)).encode() + b"\n"
    _edit(imported, "UPDATE lines SET line = ? WHERE seq = 4", (line,))
    assert log.verify()["problems"]
    rep = log.restamp()
    assert rep["rows_rehashed"] >= 1 and log.verify()["problems"] == []
    before = mirror.read_bytes()
    with pytest.raises(LogUnavailable, match="line 4"):
        log.mirror(mirror, verify=True)
    assert mirror.read_bytes() == before     # the mirror is the record of what was


def test_export_refuses_a_tampered_row_and_leaves_dest_alone(imported, tmp_path):
    dest = tmp_path / "out.jsonl"
    dest.write_bytes(b"previous\n")
    _edit(imported, "UPDATE lines SET line = ? WHERE seq = 2", (b"{}\n",))
    with pytest.raises(LogUnavailable, match="row 2"):
        _log(imported).export(dest)
    assert dest.read_bytes() == b"previous\n"
    assert not (tmp_path / "out.jsonl.exporting").exists()


def test_concurrent_appenders_lose_nothing(tmp_path):
    p = tmp_path / "git_ops.jsonl"
    AuditLog(p, backend="sqlite").append(actor="t", op="seed", args={}, decision="allowed")
    errs = []

    def go(t):
        try:
            for i in range(15):
                AuditLog(p, backend="sqlite").append(actor="t", op="commit",
                                                     args={"t": t, "i": i}, decision="allowed")
        except Exception as exc:          # pragma: no cover - reported below
            errs.append(exc)

    threads = [threading.Thread(target=go, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errs == []
    a = AuditLog(p, backend="sqlite")
    assert a.count() == 1 + 8 * 15
    assert len({(r["args"]["t"], r["args"]["i"]) for r in a.rows({"op": "commit"})}) == 120
    assert _log(p).verify()["problems"] == []


# -- the side mirror -------------------------------------------------------------------------

def test_mirror_created_then_appended_then_verified(tmp_path):
    p = tmp_path / "git_ops.jsonl"
    a = AuditLog(p, backend="sqlite")
    for i in range(5):
        a.append(actor="t", op="commit", args={"i": i}, decision="allowed")
    log = _log(p)
    mirror = tmp_path / "mirror.jsonl"
    assert log.mirror(mirror)["mode"] == "created"
    for i in range(3):
        a.append(actor="t", op="push", args={"i": i}, decision="allowed")
    rep = log.mirror(mirror)
    assert (rep["mode"], rep["appended"], rep["records"]) == ("appended", 3, 8)
    rep = log.mirror(mirror, verify=True)
    assert rep["mode"] == "verified" and rep["sha256"] == _sha(mirror)
    out = tmp_path / "out.jsonl"
    log.export(out)
    assert out.read_bytes() == mirror.read_bytes()
    assert log.mirror(mirror)["appended"] == 0


def test_mirror_refuses_a_mirror_that_is_not_a_prefix(imported, tmp_path):
    log = _log(imported)
    mirror = tmp_path / "mirror.jsonl"
    log.mirror(mirror)
    data = bytearray(mirror.read_bytes())
    data[10] ^= 1
    mirror.write_bytes(bytes(data))
    # ⚠ THE CHEAP PATH (every minute) checks size and the LAST line only, so a change mid-file
    # passes it: reading the whole mirror each minute is the cost this design avoids. What
    # catches it is --verify, which the supervisor runs before EVERY backup and which commits
    # nothing on failure. Pinned here so nobody reads the cheap path as a full check.
    assert log.mirror(mirror)["mode"] == "appended"
    with pytest.raises(LogUnavailable, match="differs from the database at line 1"):
        log.mirror(mirror, verify=True)
    assert mirror.read_bytes() == bytes(data)
    # a change to the LAST line is caught by the cheap path too
    log2_mirror = tmp_path / "m2.jsonl"
    log.mirror(log2_mirror)
    d2 = bytearray(log2_mirror.read_bytes())
    d2[-5] ^= 1
    log2_mirror.write_bytes(bytes(d2))
    with pytest.raises(LogUnavailable, match="differs from the database"):
        log.mirror(log2_mirror)


def test_mirror_refuses_a_mirror_longer_than_the_database(imported, tmp_path):
    log = _log(imported)
    mirror = tmp_path / "mirror.jsonl"
    log.mirror(mirror)
    with open(mirror, "ab") as fh:  # appendlog: test fixture grows the mirror
        fh.write(json.dumps(_row(1)).encode() + b"\n")
    with pytest.raises(LogUnavailable, match="more lines"):
        log.mirror(mirror)


def test_mirror_verify_refuses_when_the_database_does_not_verify(imported, tmp_path):
    """--verify is what runs before a backup; an index column that disagrees with its line
    leaves every mirror byte intact and must still fail the backup."""
    log = _log(imported)
    mirror = tmp_path / "mirror.jsonl"
    log.mirror(mirror)
    _edit(imported, "UPDATE lines SET c_run_id = 'forged' WHERE seq = 6")
    before = mirror.read_bytes()
    log.mirror(mirror)                     # the cheap path does not look at columns
    with pytest.raises(LogUnavailable, match="verification failed"):
        log.mirror(mirror, verify=True)
    assert mirror.read_bytes() == before


def test_the_database_rebuilds_from_its_own_mirror(tmp_path):
    """Tim, 2026-12-04: "we would need to be able to do exports to json structure so that the
    database on this can be rebuilt as needed... The database needs to be the live copy though."
    So: write through the database (live), mirror it, and rebuild a NEW database from that mirror
    alone. The rebuilt one must export the same bytes, verify clean, answer every reader the same,
    and keep taking appends on the same chain."""
    live = tmp_path / "live" / "git_ops.jsonl"
    live.parent.mkdir()
    a = AuditLog(live, backend="sqlite")
    for i in range(25):
        a.append(actor="t", op=["commit", "push", "merge"][i % 3], args={"i": i, "s": "é"},
                 decision=["started", "allowed", "refused"][i % 3],
                 refusal_class="policy" if i % 3 == 2 else None,
                 run_id=f"r{i // 3}", detail=f"[k{i}] why" if i % 3 == 2 else None)
    mirror_rep = _log(live).mirror(live, verify=True)      # the mirror sits at the data path
    assert mirror_rep["records"] == 25 and mirror_rep["sha256"] == _sha(live)

    rebuilt = tmp_path / "rebuilt" / "git_ops.jsonl"
    rebuilt.parent.mkdir()
    rebuilt.write_bytes(live.read_bytes())
    rep = _log(rebuilt).import_jsonl(rebuilt)
    assert rep["byte_identical"]
    assert rep["head"] == _log(live).verify()["head"]           # same chain, same head
    assert _log(rebuilt).verify()["problems"] == []

    A, B = AuditLog(live, backend="sqlite"), AuditLog(rebuilt, backend="sqlite")
    assert A.read() == B.read() and len(A.read()) == 25
    assert A.last_where(refusal_key="k20") == B.last_where(refusal_key="k20") is not None
    assert A.count({"op": "push"}) == B.count({"op": "push"}) == 8

    row = dict(actor="t", op="commit", args={"after": True}, decision="allowed")
    A.append(**row)
    B.append(**row)
    assert _log(live).verify()["problems"] == _log(rebuilt).verify()["problems"] == []
    assert _log(live).verify()["rows"] == _log(rebuilt).verify()["rows"] == 26


def test_restamp_leaves_rows_protected_again(imported):
    """Restamp drops the update trigger to rewrite hashes; it must be back when it returns, and
    before any append (an append also re-applies the schema, which would hide its absence)."""
    line = json.dumps(_row(99)).encode() + b"\n"
    _edit(imported, "UPDATE lines SET line = ? WHERE seq = 4", (line,))
    _log(imported).restamp()
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        _raw(imported).execute("UPDATE lines SET line = x'7b7d0a' WHERE seq = 2")


def test_a_limit_is_never_applied_before_an_unindexed_filter(tmp_path):
    """`last_where(op=..., args=...)`: `args` is not indexed, so the newest `op` row may not be
    the answer. Pushing LIMIT 1 into SQL would fetch that row, reject it, and answer None."""
    p = tmp_path / "git_ops.jsonl"
    a = AuditLog(p, backend="sqlite")
    for i in range(5):
        a.append(actor="t", op="push", args={"i": i}, decision="allowed")
    got = a.last_where(op="push", args={"i": 1})
    assert got is not None and got["args"] == {"i": 1}
    assert [r["args"]["i"] for r in a.rows({"op": "push", "actor": "t"}, reverse=True, limit=2)] \
        == [4, 3]
