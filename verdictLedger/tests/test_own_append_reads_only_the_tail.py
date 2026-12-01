"""After this process's OWN append, the next read folds only the new tail, never the whole stream.

⛔ Measured 2026-12-01 on the live stream (983 MB, 32,188 records): every call after a write
re-read the whole file and re-hashed the indexed prefix, ~5 s each, peaking the process at 5.6 GB.
Appends arriving together queued at 15-33 s against the 30 s hard lock wait.

The speed-up is only safe if it is scoped to our own writes, so half of this file is about the
cases that must STILL take the full, prefix-verifying path.
"""

import json
import time
from pathlib import Path

from core import store as store_mod

from test_the_stream_cache_is_the_stream import _cached, _full_pass, _rec, _write


def _spy_reads(monkeypatch, stream: Path):
    """Count every byte the store module reads from `stream`, by either route it has."""
    seen = {"bytes": 0, "read_bytes_calls": 0}
    real_open = open
    real_read_bytes = Path.read_bytes

    def counting_open(file, mode="r", *a, **kw):
        fh = real_open(file, mode, *a, **kw)
        if Path(file).resolve() != stream.resolve() or "b" not in mode:
            return fh
        real_read = fh.read

        def read(n=-1):
            out = real_read(n)
            seen["bytes"] += len(out)
            return out
        fh.read = read
        return fh

    def counting_read_bytes(self):
        out = real_read_bytes(self)
        if self.resolve() == stream.resolve():
            seen["read_bytes_calls"] += 1
            seen["bytes"] += len(out)
        return out

    monkeypatch.setattr(store_mod, "open", counting_open, raising=False)
    monkeypatch.setattr(Path, "read_bytes", counting_read_bytes)
    return seen


def _own_append(p, i):
    rec = _rec(i, step="s1", basis="b2", rev=i, path="p3.md")
    store_mod.Store(p).append(rec)
    return len((json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode())


def _fresh(p):
    store_mod._CACHES.pop(str(Path(p).resolve()), None)


def test_a_read_after_our_own_append_reads_only_the_tail(tmp_path, monkeypatch):
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i, path=f"p{i % 7}.md") for i in range(400)])
    prefix = p.stat().st_size
    store_mod.Store(p).records()                       # cache verified at the current file
    line_len = _own_append(p, 1000)

    seen = _spy_reads(monkeypatch, p)
    recs = store_mod.Store(p).records()
    assert len(recs) == 401, "fixture: the append was not folded"
    assert prefix > 50_000, "fixture: prefix too small to tell a tail read from a full one"
    assert seen["read_bytes_calls"] == 0, "read the WHOLE stream after our own append"
    assert seen["bytes"] == line_len, f"read {seen['bytes']} bytes for a {line_len}-byte append"
    monkeypatch.undo()
    assert _cached(p) == _full_pass(p)


def test_several_own_appends_without_a_read_between_still_match_a_full_pass(tmp_path):
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(30)])
    store_mod.Store(p).records()
    for k in range(5):
        _own_append(p, 500 + k)                        # no read between: the trust must chain
    assert _cached(p) == _full_pass(p)


def test_an_out_of_band_edit_AFTER_our_append_still_rebuilds(tmp_path):
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(20)])
    store_mod.Store(p).records()
    _own_append(p, 900)
    data = p.read_bytes()
    j = data.find(b'"PASS"', len(data) // 3)
    time.sleep(0.02)
    p.write_bytes(data[:j] + b'"FAIL"' + data[j + 6:])  # same length, mid-file
    recs, _, _ = _cached(p)
    assert "FAIL" in [r["verdict"] for r in recs], "served the pre-edit stream"
    assert _cached(p) == _full_pass(p)


def test_an_out_of_band_edit_BEFORE_our_append_is_not_laundered_by_it(tmp_path):
    """⛔ The cache last saw state A. Someone edits the file (B), then we append (C) without
    reading in between. Trusting C because WE wrote it would skip the check that catches B."""
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(20)])
    store_mod.Store(p).records()                       # cache at A
    data = p.read_bytes()
    j = data.find(b'"PASS"', len(data) // 3)
    time.sleep(0.02)
    p.write_bytes(data[:j] + b'"FAIL"' + data[j + 6:])  # B: out of band, never read
    # C: our append, straight to the store, so nothing refreshes the cache first
    rec = _rec(901)
    st = store_mod.Store(p)
    st._integrity_precheck = lambda: None              # isolate: the precheck can re-read
    st.append(rec)
    recs, _, _ = _cached(p)
    assert "FAIL" in [r["verdict"] for r in recs], "our append laundered an out-of-band edit"
    assert _cached(p) == _full_pass(p)


def test_a_write_from_ANOTHER_process_takes_the_full_path(tmp_path, monkeypatch):
    """signApprove appends from its own process: its write is not ours, whatever its shape."""
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(50)])
    store_mod.Store(p).records()
    _own_append(p, 1)
    store_mod.Store(p).records()
    time.sleep(0.02)
    _write(p, [_rec(77)], mode="a")                   # a well-formed append, not through us
    seen = _spy_reads(monkeypatch, p)
    store_mod.Store(p).records()
    assert seen["read_bytes_calls"] == 1, "a foreign write was trusted as our own"
    monkeypatch.undo()
    assert _cached(p) == _full_pass(p)


def test_the_tail_extends_the_prefix_hash_so_a_later_foreign_write_folds_incrementally(tmp_path):
    """The running hash must cover the tail we folded. If it did not, the next full-path read
    would see a prefix mismatch and rebuild from zero: still correct, silently 5 s again. Survived
    as a mutant until this test, 2026-12-01."""
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(20)])
    store_mod.Store(p).records()
    _own_append(p, 1)
    before = store_mod.Store(p).records()           # fast path
    time.sleep(0.02)
    _write(p, [_rec(77)], mode="a")                 # foreign: full path, prefix must verify
    after = store_mod.Store(p).records()
    assert len(after) == len(before) + 1
    assert after[0] is before[0], "prefix hash mismatch: the whole stream was re-parsed"


def test_a_full_read_drops_the_old_own_append_trust(tmp_path):
    """After a full read, an earlier own-append signature means nothing. An edit that lands with
    that old (size, mtime_ns), restored by a copy tool, must still be verified. Kills the mutant
    that drops the signature check on the fast path. Removing the `_trusted_sig = None` line in
    the full path survives this test, and the comment on that line explains why it can."""
    import os
    p = tmp_path / "r.jsonl"
    _fresh(p)
    _write(p, [_rec(i) for i in range(20)])
    store_mod.Store(p).records()
    _own_append(p, 1)
    st0 = p.stat()                                  # the trusted signature
    data = p.read_bytes()
    j = data.find(b'"PASS"')
    time.sleep(0.02)
    p.write_bytes(data[:j] + b'"FAIL"' + data[j + 6:])
    store_mod.Store(p).records()                    # full read of the first edit
    time.sleep(0.02)
    k = data.find(b'"PASS"', j + 6)
    edited = p.read_bytes()
    p.write_bytes(edited[:k] + b'"FAIL"' + edited[k + 6:])
    os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns))  # second edit, old signature restored
    assert (p.stat().st_size, p.stat().st_mtime_ns) == (st0.st_size, st0.st_mtime_ns), "fixture"
    recs = store_mod.Store(p).records()
    assert [r["verdict"] for r in recs].count("FAIL") == 2, "trusted a stale own-append signature"
