"""⛔⛔ A `signature` or `override` is written ONLY through signApprove, after Tim approves its bytes.

Tim, 2026-11-25, on publishRobot's split: *"That's exactly how we stop the main ZeroParadox
instance from doing a publish... I think that's exactly what we need to do here."*

Measured that day: 83 human records in the live stream, 62 of them through plain `append` and 20
through the `sign`/`override` tools, every one carrying a `who` nobody verified. The ZeroParadox
session was held back from writing `who: "Tim"` only by the Claude Code classifier, after which
the only route left was Tim at a desktop console (their SIGN-EXTERNAL-1).

These tests pin the FENCE (every :8011 route refuses), the QUEUE (dry-run validated, writes no
record), the BINDING (approval must restate the exact fields, once), and the LOCK (a second writer
process is serialised). Each fence test was confirmed by re-opening the route and watching it fail.
"""

from __future__ import annotations

import ast
import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from core import schema
from core.errors import Unavailable, UsageError, ValidationFailure
from core.signqueue import RUN_PREFIX, SignQueue
from core.store import Store

ROOT = Path(__file__).resolve().parents[1]
STEP = "check_invariants"


def _basis(v="a"):
    return {"kind": "tree", "value": v * 40, "resolved_from": "explicit"}


def _subjects():
    return [{"path": "docs/x.md", "git_blob_id": "b" * 40}]


def _fields(**over):
    f = dict(step=STEP, subjects=_subjects(), who="Tim", reason="accept the split",
             basis=_basis(), tier="H")
    f.update(over)
    return f


def _human_record(how="signature"):
    return {"schema": schema.SCHEMA_ID, "step": STEP, "tier": "H", "verdict": "PASS",
            "basis": _basis(), "subjects": _subjects(), "run": {"id": "r"},
            "decided": {"how": how, "passes": 1, "agreed": 1, "who": "Tim"}}


# -- the fence: every route an agent can reach refuses ---------------------------------------

@pytest.mark.parametrize("how", schema.HUMAN_ONLY_HOWS)
def test_append_refuses_a_human_record(ledger, how):
    with pytest.raises(UsageError) as exc:
        ledger.append(_human_record(how))
    tool = "queue_override" if how == "override" else "queue_sign"
    assert tool in exc.value.satisfied_when, "the refusal must name the route that works"
    assert ledger.store.records() == [], "a refused human record must not reach the stream"


def test_sign_and_override_refuse(ledger):
    with pytest.raises(UsageError, match="signApprove"):
        ledger.sign(**_fields())
    with pytest.raises(UsageError, match="signApprove"):
        ledger.override(**_fields())
    assert ledger.store.records() == []


def test_the_same_record_lands_on_the_human_route(human_ledger):
    """The control for the fence tests: without this, a ledger that refused EVERYTHING would
    pass them."""
    assert human_ledger.append(_human_record())["appended"] is True


def test_agent_records_are_untouched(ledger):
    from conftest import good
    assert ledger.append(good())["appended"] is True


def test_genesis_still_seeds_on_the_agent_route(ledger):
    """Genesis is stored as `how: signature` (the server's own floor marker, never a person's).
    Fencing it would brick a fresh ledger, so it goes through `_append` deliberately."""
    assert ledger.seed_genesis("c" * 40)["appended"] is True


def test_only_signapprove_opens_the_human_route():
    """⛔ `human_route=True` outside signApprove would reopen the hole from inside :8011. Source
    scan of CALLS (AST, so prose about the flag does not count) over everything that ships, and
    any keyword value other than a literal False counts — a variable could be True."""
    hits = []
    for p in ROOT.rglob("*.py"):
        rel = p.relative_to(ROOT).as_posix()
        if rel.startswith(("tests/", "data/")) or "__pycache__" in rel:
            continue
        for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "human_route" and not (
                            isinstance(kw.value, ast.Constant) and kw.value.value is False):
                        hits.append(rel)
    assert hits == ["signapprove_server/server.py"], hits


# -- the queue -------------------------------------------------------------------------------

def test_queue_writes_no_record(ledger, tmp_path):
    q = SignQueue(ledger, tmp_path / "q")
    out = q.queue(kind="signature", **_fields())
    assert out["decision"] == "allowed" and out["id"].startswith("s-")
    assert ledger.store.records() == [], "queueing must never write the record"
    assert q.pending()["count"] == 1


def test_queue_refuses_what_the_validator_would(ledger, tmp_path):
    """SIGN-EXTERNAL-1 point 3: Tim must never be asked to approve a record that cannot land."""
    q = SignQueue(ledger, tmp_path / "q")
    with pytest.raises(ValidationFailure):
        q.queue(kind="signature", **_fields(step="not_a_registered_step"))
    assert q.pending()["count"] == 0


def test_queue_refuses_a_missing_who(ledger, tmp_path):
    with pytest.raises(UsageError):
        SignQueue(ledger, tmp_path / "q").queue(kind="signature", **_fields(who="  "))


def test_the_same_fields_queue_once(ledger, tmp_path):
    q = SignQueue(ledger, tmp_path / "q")
    a = q.queue(kind="signature", **_fields())
    b = q.queue(kind="signature", **_fields())
    assert (b["decision"], b["id"]) == ("skipped", a["id"])
    assert q.pending()["count"] == 1


def test_override_takes_no_evidence(ledger, tmp_path):
    with pytest.raises(UsageError, match="evidence"):
        SignQueue(ledger, tmp_path / "q").queue(kind="override", evidence=[], **_fields())


# -- the approval ----------------------------------------------------------------------------

def _queued(ledger, tmp_path, **over):
    q = SignQueue(ledger, tmp_path / "q")
    out = q.queue(kind="signature", **_fields(**over))
    return out["id"], out["payload"]


def _approve(human_ledger, tmp_path, qid, payload, **change):
    p = {**payload, **change}
    return SignQueue(human_ledger, tmp_path / "q").approve(qid, **p)


def test_approve_needs_the_human_route(ledger, tmp_path):
    qid, payload = _queued(ledger, tmp_path)
    with pytest.raises(UsageError, match="signApprove"):
        SignQueue(ledger, tmp_path / "q").approve(qid, **payload)
    assert ledger.store.records() == []


def test_approve_writes_exactly_once_and_says_where_it_came_from(ledger, human_ledger, tmp_path):
    qid, payload = _queued(ledger, tmp_path)
    out = _approve(human_ledger, tmp_path, qid, payload)
    assert out["decision"] == "allowed"
    rec = ledger.store.get(out["record_id"])
    assert rec["decided"] == {"how": "signature", "passes": 1, "agreed": 1, "who": "Tim"}
    assert rec["run"]["id"] == RUN_PREFIX + qid
    assert rec["run"]["env"]["approved_via"] == "signApprove"
    assert rec["run"]["env"]["payload_sha256"] == out["sha256"]
    with pytest.raises(UsageError, match="recorded"):
        _approve(human_ledger, tmp_path, qid, payload)
    assert len(ledger.store.records()) == 1


@pytest.mark.parametrize("field,value", [
    ("who", "Tim Brigham"), ("reason", "something else"), ("tier", "A"),
    ("subjects", [{"path": "docs/y.md", "git_blob_id": "b" * 40}]),
    ("basis", _basis("e")), ("evidence", []), ("kind", "override"), ("step", "check_paths"),
])
def test_approve_refuses_any_field_that_differs(ledger, human_ledger, tmp_path, field, value):
    """The prompt shows the approve ARGUMENTS. If they could differ from what is written, Tim
    would be approving one record and getting another."""
    qid, payload = _queued(ledger, tmp_path)
    with pytest.raises(UsageError, match="differ"):
        _approve(human_ledger, tmp_path, qid, payload, **{field: value})
    assert ledger.store.records() == []
    assert SignQueue(ledger, tmp_path / "q").pending()["count"] == 1, "still approvable"


def test_a_withdrawn_entry_cannot_be_approved(ledger, human_ledger, tmp_path):
    qid, payload = _queued(ledger, tmp_path)
    SignQueue(ledger, tmp_path / "q").withdraw(qid, "changed my mind")
    with pytest.raises(UsageError, match="withdrawn"):
        _approve(human_ledger, tmp_path, qid, payload)
    assert ledger.store.records() == []


def test_an_edited_queue_file_is_refused(ledger, human_ledger, tmp_path):
    qid, payload = _queued(ledger, tmp_path)
    f = tmp_path / "q" / "queue.jsonl"
    rows = [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()]
    rows[0]["payload"]["who"] = "Someone Else"
    f.write_bytes(("\n".join(json.dumps(r) for r in rows) + "\n").encode())
    with pytest.raises(UsageError, match="hash"):
        _approve(human_ledger, tmp_path, qid, {**payload, "who": "Someone Else"})
    assert ledger.store.records() == []


def test_a_crash_after_writing_is_recovered_not_written_twice(ledger, human_ledger, tmp_path):
    """The record landed and the `recorded` event did not. A second approve must find the
    record by its run id rather than signing again at revision+1."""
    qid, payload = _queued(ledger, tmp_path)
    human_ledger.sign(**_fields(), run_id=RUN_PREFIX + qid)
    out = _approve(human_ledger, tmp_path, qid, payload)
    assert out["decision"] == "recovered"
    assert len(ledger.store.records()) == 1


def test_v12_still_binds_an_approved_override(ledger, human_ledger, tmp_path):
    human_ledger.sign(**_fields())
    q = SignQueue(ledger, tmp_path / "q")
    with pytest.raises(ValidationFailure) as exc:
        q.queue(kind="override", **_fields(reason="the gate erred"))
    assert any(e.startswith("V12") for e in exc.value.violations)


# -- the servers -----------------------------------------------------------------------------

def test_8011_has_no_approve_and_signapprove_has_only_approve():
    from ledger_server.server import mcp as ledger_mcp
    from signapprove_server.server import mcp as approve_mcp
    names = {t.name for t in asyncio.run(ledger_mcp.list_tools())}
    assert {"queue_sign", "queue_override", "pending_signatures", "withdraw_signature"} <= names
    assert not any("approve" in n for n in names), "approval must never be on the shared server"
    tools = asyncio.run(approve_mcp.list_tools())
    assert [t.name for t in tools] == ["approve_signature"]
    assert tools[0].annotations.readOnlyHint is False and tools[0].title


def test_approve_restates_every_queued_field():
    from core.signqueue import PAYLOAD_FIELDS
    from signapprove_server.server import mcp as approve_mcp
    params = set(asyncio.run(approve_mcp.list_tools())[0].inputSchema["properties"])
    assert set(PAYLOAD_FIELDS) <= params, "a field the prompt does not show is not approved"


# -- the cross-process lock ------------------------------------------------------------------

_HOLDER = r"""
import sys, time
sys.path.insert(0, sys.argv[1])
from mcpcommon.appendlog import cross_process_lock
with cross_process_lock(sys.argv[2], 5):
    print("held", flush=True)
    time.sleep(float(sys.argv[3]))
"""


def test_a_second_process_holding_the_lock_blocks_an_append(tmp_path):
    """⛔ Verified by making it fail: with the OS lock removed from `Store.append`, this append
    completes while the other process holds the lock."""
    data = tmp_path / "records.jsonl"
    holder = subprocess.Popen([sys.executable, "-c", _HOLDER, str(ROOT.parent), str(data), "3"],
                              stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "held"
        store = Store(data, soft_seconds=0.1, hard_seconds=0.5)
        started = time.monotonic()
        with pytest.raises(Unavailable, match="cross-process"):
            store.append({"id": "x@y#0", "step": "x"})
        assert time.monotonic() - started >= 0.4
        assert not data.exists() or data.read_bytes() == b""
    finally:
        holder.wait(timeout=10)
    # and once released, the same append goes through
    Store(data, soft_seconds=0.1, hard_seconds=2).append({"id": "x@y#0", "step": "x"})
    assert data.read_bytes().count(b"\n") == 1
