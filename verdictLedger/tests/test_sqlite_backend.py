"""The SQLite backend (core/sqlstore.py, store.SqlStore). 2026-12-04.

Tim's two conditions for the migration, and what holds each one here:
  "a bite identical copy"              test_import_export_is_byte_identical,
                                       test_appends_export_identically_to_the_jsonl_backend,
                                       test_import_refuses_a_noncanonical_line
  emergency edits possible, not silent test_emergency_edit_is_detected_named_and_acknowledgeable
                                       (+ tail deletion, atom edit, export refusal)
And the reason for all of it, memory: test_identical_subject_sets_share_one_list.
"""

import copy
import json
import sqlite3
import threading

import pytest

from core import schema, sqlstore
from core.errors import Unavailable, UsageError
from core.ledger import Ledger
from core.store import SqlStore, Store


def _rec(i, subjects=..., **extra):
    r = {"id": f"step{i % 3}@base{i}#0", "step": f"step{i % 3}", "basis": {"value": f"base{i}"},
         "revision": 0, "verdict": "PASS", "note": "ünïcode ⊥ → ε₀", **extra}
    if subjects is not ...:
        r["subjects"] = subjects
    return r


def _subjects(k):
    return [{"path": f"src/f{j}.py", "git_blob_id": f"{j:040x}"} for j in range(k)]


def _stream(path, records):
    with open(path, "wb") as fh:
        for r in records:
            fh.write((schema.serialise(r) + "\n").encode("utf-8"))


VARIED = [
    _rec(1, _subjects(3)),
    _rec(2, _subjects(3)),                                  # same set as 1
    _rec(3),                                                # no subjects key at all
    _rec(4, []),                                            # empty list: must stay distinct from absent
    _rec(5, [{"path": "a", "blob": "x"}]),                  # a legacy key shape
    _rec(6, [{"path": "a", "sha256": "y"}, {"path": "b", "git_blob_id": "1" * 40}]),
    _rec(7, "not-a-list"),                                  # left inside the body untouched
    _rec(8, _subjects(5), cost={"seconds": 1.25}, run={"config_sha": "c1"}),
]


def _sha(path):
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()


# -- byte identity -------------------------------------------------------------------------------

def test_import_export_is_byte_identical(tmp_path):
    src, db, out = tmp_path / "records.jsonl", tmp_path / "l.sqlite3", tmp_path / "out.jsonl"
    _stream(src, VARIED)
    rep = sqlstore.import_jsonl(src, db)
    assert rep["byte_identical"] and rep["records"] == len(VARIED)
    exp = sqlstore.export_jsonl(db, out)
    assert out.read_bytes() == src.read_bytes()
    assert exp["sha256"] == rep["source_sha256"] == _sha(src)


def test_import_refuses_a_noncanonical_line_and_installs_nothing(tmp_path):
    src, db = tmp_path / "records.jsonl", tmp_path / "l.sqlite3"
    _stream(src, VARIED[:2])
    with open(src, "ab") as fh:
        fh.write(b'{"step":"x","id":"x@y#0"}\n')            # keys not sorted
    with pytest.raises(UsageError, match=r"lines \[3\]"):
        sqlstore.import_jsonl(src, db)
    assert not db.exists() and not list(tmp_path.glob("l.sqlite3.*"))


def test_import_refuses_an_existing_database(tmp_path):
    src, db = tmp_path / "records.jsonl", tmp_path / "l.sqlite3"
    _stream(src, VARIED)
    sqlstore.import_jsonl(src, db)
    with pytest.raises(UsageError, match="already exists"):
        sqlstore.import_jsonl(src, db)


def test_appends_export_identically_to_the_jsonl_backend(tmp_path):
    """The same records through both backends: the database's export is the JSONL file."""
    j = Store(tmp_path / "a" / "records.jsonl")
    s = SqlStore(tmp_path / "b" / "records.jsonl", tmp_path / "b" / "l.sqlite3")
    for r in VARIED:
        j.append(copy.deepcopy(r))
        s.append(copy.deepcopy(r))
    out = tmp_path / "b" / "export.jsonl"
    sqlstore.export_jsonl(s.db_path, out)
    assert out.read_bytes() == (tmp_path / "a" / "records.jsonl").read_bytes()
    assert len((tmp_path / "a" / "records.jsonl").read_bytes()) > 500      # floor: it wrote


def test_served_records_equal_the_jsonl_backend(tmp_path):
    j = Store(tmp_path / "a" / "records.jsonl")
    s = SqlStore(tmp_path / "b" / "records.jsonl", tmp_path / "b" / "l.sqlite3")
    for r in VARIED:
        j.append(copy.deepcopy(r))
        s.append(copy.deepcopy(r))
    fresh = SqlStore(tmp_path / "b" / "records.jsonl", tmp_path / "b" / "l.sqlite3")
    assert fresh.records() == j.records()
    assert [list(r) for r in fresh.records()] == [list(r) for r in j.records()]   # key order
    assert fresh.tips() == j.tips() and fresh.ids() == j.ids()
    assert fresh.config_shas() == j.config_shas() and fresh.steps_timing() == j.steps_timing()
    assert fresh.get("step2@base8#0") == j.get("step2@base8#0")


# -- memory --------------------------------------------------------------------------------------

def test_identical_subject_sets_share_one_list(tmp_path):
    src, db = tmp_path / "records.jsonl", tmp_path / "records.jsonl.sqlite3"
    _stream(src, VARIED)
    sqlstore.import_jsonl(src, db)
    recs = SqlStore(src, db).records()
    assert recs[0]["subjects"] is recs[1]["subjects"]
    assert recs[0]["subjects"][0] is recs[7]["subjects"][0]          # one atom, shared
    assert "subjects" not in recs[2] and recs[3]["subjects"] == []


def test_shared_subjects_are_read_only_and_copy_to_plain(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(2)))
    subj = s.records()[0]["subjects"]
    with pytest.raises(TypeError, match="read-only"):
        subj.append({"path": "x"})
    with pytest.raises(TypeError, match="read-only"):
        subj[0]["path"] = "x"
    with pytest.raises(TypeError):
        subj.sort(key=str)
    d = copy.deepcopy(subj)
    d.append({"path": "x"})
    d[0]["path"] = "y"
    assert list(subj) == _subjects(2) and json.loads(json.dumps(subj)) == _subjects(2)


# -- append-only, and emergency edits ------------------------------------------------------------

def test_triggers_refuse_update_and_delete(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(2)))
    c = sqlstore.connect(s.db_path)
    for sql in ("UPDATE records SET body = '{}' WHERE seq = 1", "DELETE FROM records",
                "UPDATE atoms SET body = '{}' WHERE id = 1", "DELETE FROM atoms",
                "DELETE FROM set_members", "UPDATE set_members SET atom_id = 2"):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            c.execute(sql)
    c.close()


def _emergency(db, sql, trigger):
    c = sqlstore.connect(db)
    c.execute(f"DROP TRIGGER {trigger}")
    c.execute(sql)
    c.close()


def test_emergency_edit_is_detected_named_and_acknowledgeable(tmp_path):
    data, db = tmp_path / "records.jsonl", tmp_path / "l.sqlite3"
    s = SqlStore(data, db)
    for r in VARIED[:4]:
        s.append(copy.deepcopy(r))
    assert s.verify_integrity()["state"] == "matches"
    # the body holds everything BUT the subjects; the row keeps its subject set
    edited = dict(VARIED[1], verdict="FAIL")
    body = schema.serialise({k: v for k, v in edited.items() if k != "subjects"})
    _emergency(db, f"UPDATE records SET body = '{body}' WHERE seq = 2",
               "records_no_content_update")
    v = s.verify_integrity()
    assert v["state"] == "MODIFIED"
    assert {"table": "records", "seq": 2, "what": "content does not match its row hash"} in v["problems"]
    assert s.health()["healthy"] is False
    # the edit is SERVED (the ledger reads what is there), and it is flagged
    assert SqlStore(data, db).get("step2@base2#0")["verdict"] == "FAIL"
    with pytest.raises(Unavailable, match="row 2"):
        sqlstore.export_jsonl(db, tmp_path / "x.jsonl")
    assert not (tmp_path / "x.jsonl").exists()
    with pytest.raises(UsageError):
        s.acknowledge_breaches("", "no person")
    assert s.acknowledge_breaches("Tim", "emergency restoration test") >= 1
    assert s.verify_integrity()["state"] == "matches"
    s.append(_rec(9, _subjects(1)))                                    # the chain continues
    assert s.verify_integrity()["state"] == "matches"
    out = sqlstore.export_jsonl(db, tmp_path / "after.jsonl")
    lines = (tmp_path / "after.jsonl").read_text(encoding="utf-8").splitlines()
    assert out["records"] == 5 and json.loads(lines[1]) == edited


def test_deleted_tail_is_detected(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    _emergency(s.db_path, "DELETE FROM records WHERE seq = 3", "records_no_delete")
    v = s.verify_integrity()
    assert v["state"] == "MODIFIED" and v["problems"][0]["table"] == "meta"


def test_edited_atom_is_detected(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(2)))
    _emergency(s.db_path, """UPDATE atoms SET body = '{"git_blob_id":"x","path":"p"}' WHERE id = 1""",
               "atoms_no_content_update")
    v = s.verify_integrity()
    assert v["state"] == "MODIFIED" and v["problems"][0]["table"] == "atoms"


def test_edited_set_membership_is_detected(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(3)))
    _emergency(s.db_path, "UPDATE set_members SET atom_id = 1 WHERE ord = 2",
               "set_members_no_update")
    v = s.verify_integrity()
    assert v["state"] == "MODIFIED" and v["problems"][0]["table"] == "sets"


def test_a_tampered_chain_column_is_detected(tmp_path):
    """chain and row_sha are writable (restamp needs them), so no trigger stands in the way."""
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    c = sqlstore.connect(s.db_path)
    c.execute("UPDATE records SET chain = ? WHERE seq = 2", ("f" * 64,))
    c.close()
    v = s.verify_integrity()
    assert v["state"] == "MODIFIED"
    assert {"table": "records", "seq": 2, "what": "hash chain broken at this row"} in v["problems"]


def test_export_refuses_a_deleted_tail(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    _emergency(s.db_path, "DELETE FROM records WHERE seq = 3", "records_no_delete")
    with pytest.raises(Unavailable, match="stamped head"):
        sqlstore.export_jsonl(s.db_path, tmp_path / "x.jsonl")
    assert not (tmp_path / "x.jsonl").exists()


def test_a_foreign_edit_before_our_own_append_is_not_served_stale(tmp_path):
    """Our append must not trust its cache when someone else changed the database first."""
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(1)))
    assert s.records()[0]["verdict"] == "PASS"
    body = schema.serialise(dict(_rec(1), verdict="FAIL"))
    _emergency(s.db_path, f"UPDATE records SET body = '{body}' WHERE seq = 1",
               "records_no_content_update")
    s.append(_rec(2))
    assert s.records()[0]["verdict"] == "FAIL"


def test_import_never_installs_a_database_whose_export_differs(tmp_path, monkeypatch):
    """The last gate of import: the byte comparison. Forced here by an export that lies."""
    src, db = tmp_path / "records.jsonl", tmp_path / "l.sqlite3"
    _stream(src, VARIED)
    real = sqlstore.export_jsonl
    monkeypatch.setattr(sqlstore, "export_jsonl",
                        lambda *a, **k: dict(real(*a, **k), sha256="0" * 64))
    with pytest.raises(Unavailable, match="not byte-identical"):
        sqlstore.import_jsonl(src, db)
    assert not db.exists() and not list(tmp_path.glob("l.sqlite3.*"))


def test_export_refuses_a_broken_chain(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    c = sqlstore.connect(s.db_path)
    c.execute("UPDATE records SET chain = ? WHERE seq = 2", ("f" * 64,))
    c.close()
    with pytest.raises(Unavailable, match="chain broken at row 2"):
        sqlstore.export_jsonl(s.db_path, tmp_path / "x.jsonl")


def test_an_acknowledged_edit_by_another_process_is_not_served_stale(tmp_path):
    """Another process edits AND re-stamps (an acknowledged restoration): every chain value
    moves, the database verifies clean, and our own next append must still not fold onto the
    prefix it held before."""
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(1)))
    s.append(_rec(2))
    assert s.records()[0]["verdict"] == "PASS"
    body = schema.serialise(dict(_rec(1), verdict="FAIL"))
    c = sqlstore.connect(s.db_path)
    c.execute("DROP TRIGGER records_no_content_update")
    c.execute("BEGIN IMMEDIATE")
    c.execute(f"UPDATE records SET body = '{body}' WHERE seq = 1")
    sqlstore.restamp(c)
    c.execute("COMMIT")
    c.close()
    s.append(_rec(3))
    assert s.records()[0]["verdict"] == "FAIL"
    assert s.verify_integrity()["state"] == "matches"


def test_reading_alone_records_the_breach(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    _emergency(s.db_path, "DELETE FROM records WHERE seq = 3", "records_no_delete")
    s.records()
    assert len(s.breaches()) == 1 and s.breaches()[0]["problems"][0]["table"] == "meta"


def test_modified_even_when_the_breach_cannot_be_written(tmp_path):
    """Fail toward noticing: a breach file that cannot be written must not turn into 'matches'."""
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    s._breaches_path().mkdir()                        # unwritable as a file
    _emergency(s.db_path, "DELETE FROM records WHERE seq = 3", "records_no_delete")
    assert s.breaches() == []
    assert s.verify_integrity()["state"] == "MODIFIED"


def test_breach_is_sticky_and_recorded_once(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:3]:
        s.append(copy.deepcopy(r))
    _emergency(s.db_path, "DELETE FROM records WHERE seq = 3", "records_no_delete")
    s.verify_integrity()
    s.verify_integrity()
    SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3").records()   # cache path too
    assert len(s.breaches()) == 1


# -- other writers, concurrency ------------------------------------------------------------------

def test_a_foreign_append_is_seen_and_verified(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    s.append(_rec(1, _subjects(2)))
    assert len(s.records()) == 1
    c = sqlstore.connect(s.db_path)                     # another "process"
    c.execute("BEGIN IMMEDIATE")
    r = _rec(2, _subjects(2))
    sqlstore.insert_record(c, r, schema.serialise(r) + "\n")
    c.execute("COMMIT")
    c.close()
    assert [x["id"] for x in s.records()] == ["step1@base1#0", "step2@base2#0"]
    s.append(_rec(3))
    assert len(s.records()) == 3 and s.verify_integrity()["state"] == "matches"


def test_concurrent_appends_keep_the_chain(tmp_path):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")

    def worker(base):
        st = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
        for i in range(base, base + 25):
            st.append(_rec(i, _subjects(i % 4)))

    ts = [threading.Thread(target=worker, args=(k * 100,)) for k in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(s.records()) == 100
    assert s.verify_integrity()["state"] == "matches"


# -- choosing the backend ------------------------------------------------------------------------

def _ledger(tmp_path, config_dir):
    return Ledger(tmp_path / "records.jsonl", policy_path=config_dir / "policy.v1.json",
                  required_path=config_dir / "required.v2.json")


def test_reading_a_ledger_never_creates_a_database(tmp_path, config_dir, monkeypatch):
    """Measured 2026-12-04: construction used to create it, and the suite left one in tests/."""
    monkeypatch.setenv("ZPLEDGER_BACKEND", "sqlite")
    led = _ledger(tmp_path, config_dir)
    assert led.store.records() == [] and led.store.verify_integrity()["state"] == "absent"
    led.store.health()
    assert not (tmp_path / "records.jsonl.sqlite3").exists()
    led.store.append(_rec(1))
    assert (tmp_path / "records.jsonl.sqlite3").exists() and len(led.store.records()) == 1


def test_jsonl_mode_refuses_when_a_database_exists(tmp_path, config_dir, monkeypatch):
    monkeypatch.setenv("ZPLEDGER_BACKEND", "sqlite")
    _ledger(tmp_path, config_dir).store.append(_rec(1))
    monkeypatch.setenv("ZPLEDGER_BACKEND", "jsonl")
    with pytest.raises(Unavailable, match="only its export"):
        _ledger(tmp_path, config_dir)


def test_sqlite_mode_refuses_a_missing_database_beside_an_export(tmp_path, config_dir, monkeypatch):
    _stream(tmp_path / "records.jsonl", VARIED[:1])
    monkeypatch.setenv("ZPLEDGER_BACKEND", "sqlite")
    with pytest.raises(Unavailable, match="Refusing to start empty"):
        _ledger(tmp_path, config_dir)
    assert not (tmp_path / "records.jsonl.sqlite3").exists()


def test_unknown_backend_is_refused(tmp_path, config_dir, monkeypatch):
    monkeypatch.setenv("ZPLEDGER_BACKEND", "postgres")
    with pytest.raises(UsageError):
        _ledger(tmp_path, config_dir)


# -- the side mirror (Tim, 2026-12-04: the database is the truth; the JSON is a reference copy,
# written by a separate process, to check against "in a month's time") ---------------------------

def _mirror_setup(tmp_path, n=3):
    s = SqlStore(tmp_path / "records.jsonl", tmp_path / "l.sqlite3")
    for r in VARIED[:n]:
        s.append(copy.deepcopy(r))
    return s, tmp_path / "mirror.jsonl"


def _export_bytes(s, tmp_path):
    out = tmp_path / "check.jsonl"
    sqlstore.export_jsonl(s.db_path, out)
    return out.read_bytes()


def test_mirror_is_created_then_only_appended(tmp_path):
    s, m = _mirror_setup(tmp_path)
    assert sqlstore.mirror_jsonl(s.db_path, m)["mode"] == "created"
    first = m.read_bytes()
    for r in VARIED[3:]:
        s.append(copy.deepcopy(r))
    rep = sqlstore.mirror_jsonl(s.db_path, m)
    assert rep["mode"] == "appended" and rep["appended"] == len(VARIED) - 3
    assert m.read_bytes().startswith(first)
    assert m.read_bytes() == _export_bytes(s, tmp_path)
    assert sqlstore.mirror_jsonl(s.db_path, m)["appended"] == 0           # idempotent


def test_mirror_verify_returns_the_hash_of_what_is_on_disk(tmp_path):
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    s.append(_rec(20, _subjects(2)))
    rep = sqlstore.mirror_jsonl(s.db_path, m, verify=True)
    assert rep["verified"] and rep["appended"] == 1 and rep["records"] == 4
    assert rep["sha256"] == _sha(m)


def test_mirror_refuses_when_the_database_changed_what_it_recorded(tmp_path):
    """The month-later case: the database no longer holds what the mirror wrote down."""
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    before = m.read_bytes()
    body = schema.serialise({k: v for k, v in dict(VARIED[1], verdict="FAIL").items()
                             if k != "subjects"})
    _emergency(s.db_path, f"UPDATE records SET body = '{body}' WHERE seq = 2",
               "records_no_content_update")
    s.acknowledge_breaches("Tim", "test: an acknowledged edit still disagrees with the mirror")
    s.append(_rec(30))
    with pytest.raises(Unavailable, match="at line 2"):
        sqlstore.mirror_jsonl(s.db_path, m, verify=True)
    assert m.read_bytes() == before                                         # never rewritten


def test_mirror_cheap_check_falls_back_to_the_full_one(tmp_path):
    """A stale or missing state file must not let a damaged mirror be appended to."""
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    data = m.read_bytes()
    m.write_bytes(data.replace(b'"PASS"', b'"FAIL"', 1))                  # same size, damaged
    (tmp_path / "mirror.jsonl.mirror.json").unlink()
    s.append(_rec(40))
    with pytest.raises(Unavailable, match="at line 1"):
        sqlstore.mirror_jsonl(s.db_path, m)


def test_mirror_cheap_check_catches_a_changed_last_line(tmp_path):
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    data = m.read_bytes()
    i = data.rstrip(b"\n").rfind(b"\n") + 1
    m.write_bytes(data[:i] + data[i:].replace(b"PASS", b"FAIL", 1))        # same size, last line
    s.append(_rec(41))
    with pytest.raises(Unavailable, match="at line 3"):
        sqlstore.mirror_jsonl(s.db_path, m)


def test_mirror_never_copies_a_row_damaged_before_it_was_mirrored(tmp_path):
    """A hand edit to a row the mirror has not reached yet must not enter the reference copy."""
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    before = m.read_bytes()
    s.append(_rec(50))
    body = schema.serialise(dict(_rec(50), verdict="FAIL"))
    _emergency(s.db_path, f"UPDATE records SET body = '{body}' WHERE seq = 4",
               "records_no_content_update")
    with pytest.raises(Unavailable, match="row 4 does not rebuild"):
        sqlstore.mirror_jsonl(s.db_path, m)
    assert m.read_bytes() == before


def test_mirror_longer_than_the_database_is_refused(tmp_path):
    s, m = _mirror_setup(tmp_path)
    sqlstore.mirror_jsonl(s.db_path, m)
    with open(m, "ab") as fh:
        fh.write(b'{"id":"extra"}\n')
    with pytest.raises(Unavailable, match="more lines than the database"):
        sqlstore.mirror_jsonl(s.db_path, m, verify=True)


def test_mirror_of_a_jsonl_stream_continues_it_byte_for_byte(tmp_path):
    """The cutover shape: the frozen records.jsonl becomes the mirror's first lines."""
    src = tmp_path / "records.jsonl"
    _stream(src, VARIED[:4])
    db = tmp_path / "records.jsonl.sqlite3"
    sqlstore.import_jsonl(src, db)
    s = SqlStore(src, db)
    for r in VARIED[4:]:
        s.append(copy.deepcopy(r))
    rep = sqlstore.mirror_jsonl(db, src)                                    # no state file yet
    assert rep["mode"] == "verified" and rep["appended"] == len(VARIED) - 4
    j = tmp_path / "j" / "records.jsonl"
    j.parent.mkdir()
    _stream(j, VARIED)
    assert src.read_bytes() == j.read_bytes()
