"""The scope audit is carried between calls, and must equal a fresh pass over every record.

Measured 2026-12-23 on 38,333 records: the write took 0.02 s and this audit about 15 s, on
every append, for a field that never blocks. It is now folded over new records only, so each
test here compares the carried answer with one computed from nothing.
"""
import json

import pytest

from core import inventory as inv
from core import store as store_mod
from core.sqlstore import FrozenList

A = ("a", ("in/*",), ("in/skip/*",), frozenset({"switch.json"}))
B = ("b", ("*.md",), (), frozenset())
PATHS = ["in/x.py", "out/y.py", "in/skip/z.py", "switch.json", "r.md"]


def _rec(i, step, paths):
    return {"id": f"{step}-{i}", "step": step, "basis": {"value": f"b{i}"}, "revision": 0,
            "verdict": "PASS", "run": {},
            "subjects": [{"path": p, "git_blob_id": f"{i:040x}"} for p in paths]}


def _write(path, recs, mode="ab"):
    with open(path, mode) as f:
        for r in recs:
            f.write((json.dumps(r) + "\n").encode())


def _fresh(records, rules):
    return inv._scope_audit_fold({}, list(records), rules)


def _stream(tmp_path):
    p = tmp_path / "r.jsonl"
    _write(p, [_rec(i, "ab"[i % 2], PATHS[: 1 + i % 5]) for i in range(40)], "wb")
    return p


def test_the_answer_itself_is_right():
    got = _fresh([_rec(0, "a", ["in/x.py"]), _rec(1, "a", PATHS), _rec(2, "a", ["out/y.py"]),
                  _rec(3, "b", ["out/y.py"])], [A])
    assert got == {A: ({"out/y.py": 2, "in/skip/z.py": 1, "r.md": 1}, 2, "a-1")}


def test_after_each_append_it_equals_a_fresh_pass(tmp_path):
    p = _stream(tmp_path)
    st = store_mod.Store(p)
    for k in range(5):
        recs = st.records()
        got = inv._scope_audit(recs, [A, B])
        assert got == _fresh(recs, [A, B]) and got[A][1] > 0
        _write(p, [_rec(100 + k, "a", PATHS)])


def test_only_the_new_records_are_walked(tmp_path, monkeypatch):
    p = _stream(tmp_path)
    st = store_mod.Store(p)
    walked, real = [], inv._scope_audit_fold
    monkeypatch.setattr(inv, "_scope_audit_fold",
                        lambda base, recs, rules: (walked.append(len(recs)), real(base, recs, rules))[1])
    inv._scope_audit(st.records(), [A, B])
    inv._scope_audit(st.records(), [A, B])
    _write(p, [_rec(100, "a", PATHS)])
    inv._scope_audit(st.records(), [A, B])
    assert walked == [40, 1]


def test_an_older_snapshot_keeps_its_own_answer(tmp_path):
    p = _stream(tmp_path)
    st = store_mod.Store(p)
    old = st.records()
    before = inv._scope_audit(old, [A])
    held = json.dumps(before[A], sort_keys=True)
    _write(p, [_rec(100, "a", PATHS)])
    new = st.records()
    assert inv._scope_audit(new, [A])[A][1] == before[A][1] + 1
    assert json.dumps(before[A], sort_keys=True) == held, "a shared result was mutated"
    assert inv._scope_audit(old, [A]) == _fresh(old, [A])


@pytest.mark.parametrize("changed", [
    ("a", ("out/*",), ("in/skip/*",), frozenset({"switch.json"})),
    ("a", ("in/*",), (), frozenset({"switch.json"})),
    ("a", ("in/*",), ("in/skip/*",), frozenset()),
])
def test_a_changed_rule_is_never_served_the_old_answer(tmp_path, changed):
    """The registry is re-read on every call, so any part of a rule can change under the cache."""
    recs = store_mod.Store(_stream(tmp_path)).records()
    was = inv._scope_audit(recs, [A])[A]
    now = inv._scope_audit(recs, [changed])[changed]
    assert now == _fresh(recs, [changed])[changed] and now != was


def test_a_rewritten_stream_starts_again(tmp_path):
    p = _stream(tmp_path)
    inv._scope_audit(store_mod.Store(p).records(), [A])
    _write(p, [_rec(i, "a", ["out/other.py"]) for i in range(60)], "wb")
    recs = store_mod.Store(p).records()
    assert inv._scope_audit(recs, [A]) == {A: ({"out/other.py": 60}, 60, "a-0")}


def test_a_shared_subject_list_is_judged_per_rule():
    """Records with equal subjects share one list. Two rules on it must not share a verdict."""
    shared = FrozenList([{"path": "r.md"}, {"path": "out/y.py"}])
    recs = [dict(_rec(i, "a", []), subjects=shared) for i in range(3)]
    a2 = ("a", ("*.md",), (), frozenset())
    got = _fresh(recs, [A, a2])
    assert got[A] == ({"r.md": 3, "out/y.py": 3}, 3, "a-0")
    assert got[a2] == ({"out/y.py": 3}, 3, "a-0")
