"""READ-ONLY ON THE INDEXED TREES, measured rather than asserted.

Two controls, because each covers what the other cannot:
  dynamic   index + every query mode + rescans over a real tree; every path, byte and mtime is
            identical afterwards. Catches a write that actually happens.
  static    the only source-file access in notes_core is `open(..., "rb")`. Catches a write
            path that this fixture happens not to exercise.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from notes_core import index as idx
from notes_core.index import Store


def _snapshot(root: Path) -> dict:
    out = {}
    for p in sorted(root.rglob("*")):
        st = p.stat()
        out[p.relative_to(root).as_posix()] = (
            p.is_dir(), p.read_bytes() if p.is_file() else None, st.st_mtime_ns)
    return out


def test_indexing_and_querying_change_nothing_on_disk(tmp_path):
    notes = tmp_path / "notes"
    for i in range(30):
        f = notes / ("d%d" % (i % 4)) / ("n%d.md" % i)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(("note %d mentions four poles and ε₀\n\nsecond ⊥ para\n" % i).encode())
    (notes / "bad.md").write_bytes(b"\xff\xfe not utf8 four poles\n")
    cfg = tmp_path / "roots.json"
    cfg.write_text(json.dumps({"roots": [
        {"name": "n", "path": str(notes), "include": ["**/*.md"]}]}), encoding="utf-8")
    before = _snapshot(notes)
    assert len(before) > 30                       # floor: the snapshot actually saw the tree
    s = Store(cfg, tmp_path / "db" / "i.sqlite3")
    s.scan()
    for mode, q in (("words", '"four poles"'), ("stem", "pole"), ("substring", "⊥")):
        assert s.search(q, mode=mode)["total"] > 0
    s.search("poles", group_by_file=True)
    s.scan()
    s.status()
    assert _snapshot(notes) == before
    assert s.status()["files_decode_replaced"] == 1


def test_source_files_are_only_ever_opened_rb():
    src = Path(idx.__file__).read_text(encoding="utf-8")
    opens = re.findall(r"\bopen\(([^\n]*)", src)
    assert len(opens) >= 1                        # floor: the pattern found the real call
    assert all('"rb"' in o for o in opens), opens
    for banned in (r"\.write_(text|bytes)\(", r"\.unlink\(", r"\.rename\(", r"\.replace\(\w",
                   r"os\.remove", r"shutil\.", r"\.rmdir\(", r"\.touch\("):
        assert not re.search(banned, src), banned
    # The one mkdir is the index's own directory, which Store refuses inside any root.
    assert re.findall(r"\.mkdir\(", src) == [".mkdir("]
    assert "self.db_path.parent.mkdir" in src
