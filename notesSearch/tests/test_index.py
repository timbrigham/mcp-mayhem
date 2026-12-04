"""Behaviour of the index: query modes, honest counts, coverage states, incremental rescans."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from notes_core.index import NotesError, Store, blocks, glob_to_regex


def _write(p: Path, text: str, raw: bytes | None = None) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(raw if raw is not None else text.encode("utf-8"))


@pytest.fixture
def env(tmp_path):
    notes = tmp_path / "notes"
    _write(notes / "a.md", "# Title\n\nThe four poles meet at the still point.\n\n"
                           "A bounce then some words here and epsilon later.\n")
    _write(notes / "sub" / "tim_rulings_1.md", "Ruling: the ordinal ε₀ is the bound.\n"
                                                "Second line says x ⊥ y in ℤ.\n")
    _write(notes / "sub" / "other.md", "poles poles poles\n\nfirst-steps invariant landed\n")
    _write(notes / "skip.txt", "four poles in a txt file is not included\n")
    _write(notes / ".lake" / "x.md", "four poles inside an excluded tree\n")
    _write(notes / "crlf.md", "", raw="﻿line one\r\n\r\nfour poles on line three\r\n"
                                      .encode("utf-8"))
    mem = tmp_path / "memory"
    _write(mem / "m.md", "memory mentions four poles too\n")
    cfg = tmp_path / "cfg" / "roots.json"
    _write(cfg, json.dumps({"roots": [
        {"name": "notes", "path": str(notes), "include": ["**/*.md"], "exclude": [".lake/**"]},
        {"name": "memory", "path": str(mem), "include": ["*.md"]},
    ]}))
    store = Store(cfg, tmp_path / "db" / "index.sqlite3")
    return store, notes, mem, tmp_path


def test_blocks_split_on_blank_lines_and_cap():
    assert blocks("a\nb\n\n\nc\n") == [(1, 2, "a\nb"), (5, 5, "c")]
    long = "\n".join("x%d" % i for i in range(95))
    got = blocks(long)
    assert [(a, b) for a, b, _ in got] == [(1, 40), (41, 80), (81, 95)]


def test_glob_semantics():
    assert glob_to_regex("**/*.md").match("a.md") and glob_to_regex("**/*.md").match("x/y/a.md")
    assert not glob_to_regex("*.md").match("x/a.md")
    assert glob_to_regex("sub/tim_rulings_*.md").match("SUB/Tim_Rulings_9.md")
    assert glob_to_regex(".lake/**").match(".lake/")


def test_never_indexed_is_a_refusal_not_an_empty_list(env):
    store, *_ = env
    with pytest.raises(NotesError) as e:
        store.search("poles", fresh=False)
    assert e.value.error_type == "unavailable" and "never_indexed" in str(e.value)


def test_phrase_counts_and_exclusions(env):
    store, *_ = env
    out = store.search('"four poles"')
    paths = sorted((r["root"], r["path"]) for r in out["results"])
    # .lake excluded, .txt not included, memory counted: exact count is the claim.
    assert paths == [("memory", "m.md"), ("notes", "a.md"), ("notes", "crlf.md")]
    assert out["total"] == 3 and out["total_files"] == 3 and out["truncated"] == 0
    assert out["complete"] is True
    assert set(out["coverage"]) == {"notes", "memory"}


def test_limit_truncates_but_total_stays_exact(env):
    store, *_ = env
    out = store.search('"four poles"', limit=1)
    assert out["total"] == 3 and out["returned"] == 1 and out["truncated"] == 2
    counts = store.search('"four poles"', limit=0)
    assert counts["total"] == 3 and counts["results"] == []


def test_line_numbers_including_crlf_and_bom(env):
    store, *_ = env
    by = {r["path"]: r for r in store.search('"four poles"', roots=["notes"])["results"]}
    assert by["a.md"]["line"] == 3 and by["a.md"]["line_located"] is True
    assert by["crlf.md"]["line"] == 3


def test_near_and_prefix_and_stem(env):
    store, *_ = env
    assert store.search("NEAR(bounce epsilon, 10)")["total"] == 1
    assert store.search("NEAR(bounce epsilon, 2)")["total"] == 0
    assert store.search("ordin*")["total"] == 1
    assert store.search("pole")["total"] == 0              # words: no stemming
    assert store.search("pole", mode="stem")["total_files"] == 4


def test_unicode_and_substring(env):
    store, *_ = env
    assert store.search("ε₀")["total"] == 1
    assert store.search("ℤ")["total"] == 1
    out = store.search("⊥", mode="substring")
    assert out["total"] == 1 and out["results"][0]["line"] == 2
    assert "[⊥]" in out["results"][0]["snippet"]


def test_hyphen_needs_quotes_and_syntax_error_is_usage(env):
    store, *_ = env
    assert store.search('"first-steps"')["total"] == 1
    with pytest.raises(NotesError) as e:
        store.search('"unbalanced')
    assert e.value.error_type == "usage" and "substring" in e.value.satisfied_when


def test_path_glob_and_roots_filters(env):
    store, *_ = env
    out = store.search("ε₀", path_glob="**/tim_rulings_*.md")
    assert out["total"] == 1
    with pytest.raises(NotesError):                     # * stays in folder: selects no file
        store.search("ε₀", path_glob="tim_rulings_*.md")
    assert store.search('"four poles"', roots=["memory"])["total"] == 1
    with pytest.raises(NotesError) as e:
        store.search("x", roots=["nope"])
    assert e.value.error_type == "usage"


def test_group_by_file(env):
    store, *_ = env
    out = store.search("poles", group_by_file=True)
    assert out["unit"] == "files" and out["total_files"] == out["returned"] == 4
    assert all("blocks" in r for r in out["results"])


def test_incremental_rescan_add_change_delete(env):
    store, notes, *_ = env
    store.scan()
    _write(notes / "new.md", "a brand new zebracorn\n")
    (notes / "sub" / "other.md").unlink()
    p = notes / "a.md"
    _write(p, "rewritten without the phrase\n")
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
    scans = {s["root"]: s for s in store.scan(["notes"])}
    assert scans["notes"]["changed"] == 2 and scans["notes"]["removed"] == 1
    assert store.search("zebracorn")["total"] == 1
    assert store.search('"first-steps"')["total"] == 0
    assert store.search('"four poles"', roots=["notes"])["total"] == 1   # only crlf.md now


def test_fresh_search_sees_a_file_saved_a_moment_ago(env):
    store, notes, *_ = env
    store.scan()
    _write(notes / "just_now.md", "quokkaphrase appears\n")
    assert store.search("quokkaphrase", fresh=False)["total"] == 0
    assert store.search("quokkaphrase")["total"] == 1


def test_missing_root_refuses_as_config(env):
    store, notes, mem, tmp = env
    store.scan()
    for f in mem.iterdir():
        f.unlink()
    mem.rmdir()
    with pytest.raises(NotesError) as e:
        store.search("poles")
    assert e.value.error_type == "config" and "memory=missing" in str(e.value)
    assert store.search("poles", roots=["notes"])["total"] > 0


def test_stale_root_answers_incomplete(env, monkeypatch):
    store, *_ = env
    store.scan()
    monkeypatch.setattr(time, "time", lambda real=time.time: real() + 10_000)
    out = store.search("poles", fresh=False)
    assert out["complete"] is False and out["coverage"]["notes"]["state"] == "stale"


def test_index_refused_inside_a_root_or_a_git_tree(env):
    store, notes, mem, tmp = env
    with pytest.raises(NotesError) as e:
        Store(store.config_path, notes / "idx.sqlite3")
    assert e.value.error_type == "config" and "inside root" in str(e.value)
    repo = tmp / "repo"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(NotesError) as e:
        Store(store.config_path, repo / "deep" / "idx.sqlite3")
    assert "git work tree" in str(e.value)


def test_config_errors_are_config(tmp_path):
    with pytest.raises(NotesError) as e:
        Store(tmp_path / "missing.json", tmp_path / "db" / "i.sqlite3")
    assert e.value.error_type == "config"
    cfg = tmp_path / "empty.json"
    cfg.write_text('{"roots": []}', encoding="utf-8")
    with pytest.raises(NotesError) as e:
        Store(cfg, tmp_path / "db" / "i.sqlite3")
    assert "names no roots" in str(e.value)


def test_a_root_whose_path_changed_drops_its_old_rows(env):
    store, notes, mem, tmp = env
    store.scan()
    other = tmp / "other"
    _write(other / "o.md", "entirely different content\n")
    cfg = json.loads(store.config_path.read_text(encoding="utf-8"))
    cfg["roots"][1]["path"] = str(other)
    store.config_path.write_text(json.dumps(cfg), encoding="utf-8")
    s2 = Store(store.config_path, store.db_path)
    with pytest.raises(NotesError):
        s2.search("memory", roots=["memory"], fresh=False)   # never_indexed under the new path
    assert s2.search("memory", roots=["memory"])["total"] == 0
    assert s2.search("entirely", roots=["memory"])["total"] == 1


def test_an_unreadable_file_is_reported_and_marks_the_answer_incomplete(env, monkeypatch):
    store, notes, *_ = env
    real_open = open

    def flaky(path, *a, **k):
        if str(path).endswith("other.md"):
            raise PermissionError("locked by another process")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", flaky)
    out = store.search("poles")
    assert out["complete"] is False and out["coverage"]["notes"]["skipped"] == 1
    entries = store.status()["roots"]["notes"]["skipped_entries"]
    assert entries == [{"path": "sub/other.md", "error": "locked by another process"}]


def test_an_excluded_tree_is_pruned_not_walked(env, monkeypatch):
    """`.lake` holds vendored Mathlib: excluding its files but still WALKING it would cost the
    whole tree on every rescan, and the exclude filter alone would hide that completely."""
    store, *_ = env
    visited = []
    real = os.scandir
    monkeypatch.setattr(os, "scandir", lambda d: (visited.append(Path(d).name), real(d))[1])
    store.scan(["notes"])
    assert "sub" in visited and ".lake" not in visited


def test_path_change_cannot_serve_old_text_for_a_same_named_file(env):
    """A rescan alone would keep an old row whose relpath, size and mtime match a file under
    the new path, so the old TEXT would answer for the new file. The drop on path change is
    what prevents that."""
    store, notes, mem, tmp = env
    store.scan()
    old = mem / "m.md"
    other = tmp / "other"
    new = other / "m.md"
    body = old.read_bytes()
    _write(new, "", raw=b"Z" * (len(body) - 1) + b"\n")
    st = old.stat()
    os.utime(new, ns=(st.st_atime_ns, st.st_mtime_ns))
    cfg = json.loads(store.config_path.read_text(encoding="utf-8"))
    cfg["roots"][1]["path"] = str(other)
    store.config_path.write_text(json.dumps(cfg), encoding="utf-8")
    s2 = Store(store.config_path, store.db_path)
    assert s2.search('"four poles"', roots=["memory"])["total"] == 0


def test_a_glob_matching_no_file_refuses_instead_of_reporting_zero(env):
    store, *_ = env
    with pytest.raises(NotesError) as e:
        store.search("ruling", path_glob="**/tim_ruling_*.md")       # files are tim_rulings_*
    assert e.value.error_type == "usage" and "matches no indexed file" in str(e.value)
    out = store.search("nothingmatcheszz", path_glob="**/tim_rulings_*.md")
    assert out["total"] == 0 and out["glob_files"] == 1              # a real miss: it looked
    assert store.search("poles")["glob_files"] is None


def test_a_glob_matching_files_only_in_an_unrequested_root_still_refuses(env):
    store, *_ = env
    # Index EVERY root first. Measured: without this, `fresh` scans only `notes`, m.md is not in
    # the index at all, and the refusal fires for that reason, so a count that ignored `roots`
    # survived mutation.
    store.scan()
    assert store.search("memory", roots=["memory"], path_glob="m.md")["glob_files"] == 1
    with pytest.raises(NotesError):
        store.search("memory", roots=["notes"], path_glob="m.md")       # m.md is in memory


def test_a_words_query_with_a_symbol_only_term_refuses(env):
    store, *_ = env
    for q in ("⊥", "→ ⊥", "x AND ⊥", '"⊥"'):
        with pytest.raises(NotesError) as e:
            store.search(q)
        assert e.value.error_type == "usage" and "substring" in e.value.satisfied_when, q
    with pytest.raises(NotesError):
        store.search("⊥", mode="stem")
    assert store.search('"x ⊥ y"')["total"] == 1                    # phrase keeps x y
    assert store.search("ε₀")["total"] == 1 and store.search("ℤ")["total"] == 1
    assert store.search("⊥", mode="substring")["total"] == 1


# ---------------------------------------------------------------- content identity (sha256)

def _same_stat_rewrite(p: Path, new: bytes) -> None:
    """New content, SAME size and SAME mtime: the edit (mtime, size) cannot see."""
    st = p.stat()
    assert len(new) == st.st_size
    p.write_bytes(new)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert p.stat().st_mtime_ns == st.st_mtime_ns and p.stat().st_size == st.st_size


def test_a_stat_preserving_edit_is_caught_by_the_hash_pass(env):
    store, notes, *_ = env
    store.scan()
    p = notes / "sub" / "other.md"
    body = p.read_bytes()
    _same_stat_rewrite(p, body.replace(b"invariant", b"walrusbox"))
    quick = {s["root"]: s for s in store.scan(["notes"], full=False)}["notes"]
    assert quick["hashed"] == 0 and quick["verified"] is False      # trusted the stat
    assert store.search("walrusbox", fresh=False)["total"] == 0      # the known blind spot
    full = {s["root"]: s for s in store.scan(["notes"])}["notes"]
    assert full["stat_blind"] == 1 and full["changed"] == 1 and full["verified"] is True
    assert store.search("walrusbox", fresh=False)["total"] == 1
    assert store.search("invariant", fresh=False)["total"] == 0


def test_a_touch_is_not_reindexed(env):
    store, notes, *_ = env
    store.scan()
    p = notes / "a.md"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    s = {x["root"]: x for x in store.scan(["notes"], full=False)}["notes"]
    assert s["touched"] == 1 and s["changed"] == 0 and s["hashed"] == 1
    s = {x["root"]: x for x in store.scan(["notes"], full=False)}["notes"]
    assert s["hashed"] == 0                                           # new stat was recorded


def test_results_carry_the_sha256_of_the_indexed_bytes(env):
    import hashlib
    store, notes, *_ = env
    r = store.search('"four poles"', roots=["notes"], path_glob="a.md")["results"][0]
    assert r["sha256"] == hashlib.sha256((notes / "a.md").read_bytes()).hexdigest()
    g = store.search("poles", group_by_file=True, roots=["notes"], path_glob="a.md")
    assert g["results"][0]["sha256"] == r["sha256"]


def test_stale_keys_to_the_last_hash_pass_not_the_last_scan(env, monkeypatch):
    store, *_ = env
    store.scan()                                                      # verified now
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 10_000)
    out = store.search("poles")                                       # quick scan, trusts stat
    assert out["coverage"]["notes"]["state"] == "stale" and out["complete"] is False
    store.scan(["notes"])                                             # full pass, at the fake now
    out = store.search("poles", roots=["notes"])
    assert out["coverage"]["notes"]["state"] == "indexed" and out["complete"] is True


def test_a_first_build_by_a_quick_scan_counts_as_verified(env):
    store, *_ = env
    s = {x["root"]: x for x in store.scan(full=False)}
    assert s["notes"]["verified"] is True and s["notes"]["hashed"] == s["notes"]["files"]


def test_an_index_from_the_old_schema_is_rebuilt_not_trusted(env):
    import sqlite3
    store, *_ = env
    store.scan()
    with sqlite3.connect(store.db_path) as c:
        c.execute("UPDATE meta SET value='1' WHERE key='schema'")
    s2 = Store(store.config_path, store.db_path)
    with pytest.raises(NotesError) as e:
        s2.search("poles", fresh=False)
    assert "never_indexed" in str(e.value)


# ---------------------------------------------------------------- what was searched, when

def test_every_answer_states_what_was_searched(env):
    store, notes, mem, tmp = env
    out = store.search("nothingmatcheszz")
    s = out["searched"]
    assert out["total"] == 0
    assert s["files_searched"] == sum(v["files"] for v in out["coverage"].values()) == 5
    for name in ("notes", "memory"):
        v = out["coverage"][name]
        assert ("%s = %s" % (name, v["path"])) in s["statement"]
        assert v["verified_at"] in s["statement"]
        assert str(v["include"]) in s["statement"]
    assert "Searched 5 files" in s["statement"] and "Not searched" in s["statement"]
    assert "(4 files indexed in this root" in s["statement"]   # root total, named as such


def test_a_glob_narrows_the_stated_scope(env):
    store, *_ = env
    s = store.search("ruling", path_glob="**/tim_rulings_*.md")
    assert s["searched"]["files_searched"] == s["glob_files"] == 1
    assert "selected by path_glob '**/tim_rulings_*.md'" in s["searched"]["statement"]


def test_scope_digest_is_the_rules_not_the_query(env):
    store, *_ = env
    a = store.search("poles")["searched"]["scope_digest"]
    assert store.search("ordinal", mode="stem")["searched"]["scope_digest"] == a
    assert store.search("poles", roots=["notes"])["searched"]["scope_digest"] != a
    assert store.search("poles", path_glob="**/*.md")["searched"]["scope_digest"] != a


def test_scope_digest_moves_when_an_exclude_changes(env):
    store, notes, mem, tmp = env
    a = store.search("poles")["searched"]["scope_digest"]
    cfg = json.loads(store.config_path.read_text(encoding="utf-8"))
    cfg["roots"][0]["exclude"] = [".lake/**", "skip/**"]
    store.config_path.write_text(json.dumps(cfg), encoding="utf-8")
    s2 = Store(store.config_path, store.db_path)
    assert s2.search("poles")["searched"]["scope_digest"] != a


def test_content_digest_moves_with_bytes_not_with_timestamps(env):
    store, notes, *_ = env
    a = store.search("poles")["searched"]["content_digest"]
    assert store.search("ordinal")["searched"]["content_digest"] == a      # query-independent
    p = notes / "a.md"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert store.search("poles")["searched"]["content_digest"] == a        # touch: same bytes
    _write(notes / "added.md", "new file\n")
    b = store.search("poles")["searched"]["content_digest"]
    assert b != a
    _same_stat_rewrite(notes / "added.md", b"NEW file\n")
    store.scan(["notes"])                                                   # hash pass
    assert store.search("poles", fresh=False)["searched"]["content_digest"] != b


def test_declared_out_of_scope_is_served_and_labelled(env):
    store, *_ = env
    cfg = json.loads(store.config_path.read_text(encoding="utf-8"))
    cfg["roots"][0]["declared_out_of_scope"] = ["transcripts/*.jsonl: a separate tool"]
    store.config_path.write_text(json.dumps(cfg), encoding="utf-8")
    s2 = Store(store.config_path, store.db_path)
    out = s2.search("poles")
    assert out["coverage"]["notes"]["declared_out_of_scope"] == ["transcripts/*.jsonl: a separate tool"]
    assert "Declared out of scope (config prose, not checked here): notes: transcripts/*.jsonl" \
        in out["searched"]["statement"]


def test_status_states_the_whole_index_scope(env):
    store, *_ = env
    store.scan()
    st = store.status()
    assert st["searched"]["files_searched"] == 5
    assert st["searched"]["scope_digest"] == store.search("poles")["searched"]["scope_digest"]


# ---------------------------------------------------------------- substring across wraps

def test_substring_matches_across_a_hard_line_wrap(env):
    """zeroparadox-7c round 5: a phrase wrapped onto the next line, with indentation, returned
    total 0 / complete true in substring mode."""
    store, notes, *_ = env
    _write(notes / "wrap.md", "intro line\nword-boundary `git` or\n         `gh` and denies it\n")
    out = store.search("word-boundary `git` or `gh` and denies", mode="substring")
    assert out["total"] == 1
    r = out["results"][0]
    assert r["path"] == "wrap.md" and r["line"] == 2 and r["line_located"] is True
    assert "[word-boundary `git` or `gh` and denies]" in r["snippet"]
    # tabs, runs of spaces and CRLF all collapse the same way, in the query too
    assert store.search("word-boundary   `git`\tor `gh`", mode="substring")["total"] == 1


def test_substring_still_does_not_cross_a_paragraph(env):
    store, notes, *_ = env
    _write(notes / "paras.md", "end of one\n\nstart of two\n")
    assert store.search("one start", mode="substring")["total"] == 0
    assert store.search("one\nstart", mode="substring")["total"] == 0


def test_substring_line_is_where_the_match_starts(env):
    store, notes, *_ = env
    _write(notes / "deep.md", "alpha\nbeta\ngamma delta\nepsilon\n")
    r = store.search("delta epsilon", mode="substring")["results"][0]
    assert r["line"] == 3 and r["block"] == [1, 4]


# ---------------------------------------------------------------- non-UTF-8 in the scope

def test_searched_block_names_files_indexed_with_replacements(env):
    store, notes, *_ = env
    (notes / "bad.md").write_bytes(b"\xff\xfe broken bytes four poles\n")
    s = store.search("poles")["searched"]
    assert s["decode_replaced"] == 1 and s["decode_replaced_paths"] == ["notes/bad.md"]
    assert "1 of the searched files are not valid UTF-8" in s["statement"]
    assert "notes/bad.md" in s["statement"]
    clean = store.search("poles", roots=["memory"])["searched"]
    assert clean["decode_replaced"] == 0 and "UTF-8" not in clean["statement"]
    assert store.search("poles", path_glob="a.md")["searched"]["decode_replaced"] == 0


# ---------------------------------------------------------------- WAL housekeeping

def test_checkpoint_truncates_the_wal_and_loses_nothing(env):
    store, *_ = env
    store.scan()
    before = store.search('"four poles"', fresh=False)["total"]
    assert store.wal_bytes() > 0                       # floor: there was something to fold in
    out = store.checkpoint()
    assert out["state"] == "done" and out["wal_bytes_before"] > 0
    assert out["wal_bytes_after"] == 0 == store.wal_bytes()
    assert store.search('"four poles"', fresh=False)["total"] == before
    st = store.status()
    assert st["last_checkpoint"]["state"] == "done" and st["checkpoint_seconds"] == 3600


def test_a_reader_blocking_the_checkpoint_reports_busy(env):
    import sqlite3
    store, *_ = env
    store.scan()
    r = sqlite3.connect(store.db_path)
    r.execute("BEGIN")
    r.execute("SELECT COUNT(*) FROM files").fetchone()  # holds a read snapshot
    try:
        t0 = time.monotonic()
        out = store.checkpoint()
        # bounded: a blocked checkpoint holds the scan lock, so it must give up quickly
        assert time.monotonic() - t0 < 10, "checkpoint stalled behind a reader"
        assert out["state"] == "busy" and "reader" in out["reason"]
        assert store.status()["last_checkpoint"]["state"] == "busy"
    finally:
        r.rollback()
        r.close()
    assert store.checkpoint()["state"] == "done"


def test_status_says_never_before_any_checkpoint(env):
    store, *_ = env
    assert store.status()["last_checkpoint"] == {"state": "never"}


def test_background_checkpoints_at_startup_then_on_schedule(env, monkeypatch):
    import threading
    store, *_ = env
    calls = []
    real = store.checkpoint
    monkeypatch.setattr(store, "checkpoint", lambda wait=60: (calls.append(1), real(wait))[1])
    store.rescan_seconds, store.checkpoint_seconds = 0.05, 3600
    stop = threading.Event()
    t = threading.Thread(target=store.run_background, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.6)
    stop.set(); t.join(5)
    assert len(calls) == 1                              # at startup, then not again within the hour
    assert store.last_checkpoint["state"] == "done"


def test_a_busy_checkpoint_is_retried_on_the_next_tick(env, monkeypatch):
    import threading
    store, *_ = env
    states = iter(["busy", "busy", "done"])
    calls = []

    def fake(wait=60):
        calls.append(1)
        return {"state": next(states, "done")}

    monkeypatch.setattr(store, "checkpoint", fake)
    store.rescan_seconds, store.checkpoint_seconds = 0.05, 3600
    stop = threading.Event()
    t = threading.Thread(target=store.run_background, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.8)
    stop.set(); t.join(5)
    assert len(calls) == 3                              # busy, busy, done, then the hour wait
