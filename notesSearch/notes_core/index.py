"""Full-text index over private Markdown (and other text) trees, kept ON THIS HOST.

Built 2026-12-03 at Tim's request. The need was measured by the ZeroParadox session on
2026-12-02: "familiar" sweeps (has-this-been-said-before) over ~8,200 notes files took three to
eight minutes each, Claude Code's Grep timed out on the notes folder, and agents fell back to
shell grep plus positive controls to prove coverage. markdown-vault-mcp was vetted first and
declined (one source dir; read-only is an env flag defaulting OFF in a package that also ships
git push, webhooks and writer tools; 79k lines on a different MCP stack).

THREE PROPERTIES ARE THE WHOLE POINT, and each is enforced in code rather than in config:

1. READ-ONLY ON THE INDEXED TREES BY CONSTRUCTION. The only operation this module performs on a
   source file is `open(path, "rb")` and `os.scandir`. There is no write path to disable.
   tests/test_read_only.py snapshots every byte and mtime before and after a full index.
2. THE INDEX NEVER LEAVES THE HOST. It holds copies of private text, so `Store` refuses an index
   path inside ANY git work tree. That is not hypothetical: mcp-mayhem's `.mcp-local/` is the
   obvious home for run data and is pushed to GitHub by the supervisor's backup.
3. ABSENCE IS NEVER AN EMPTY LIST. A root that was never indexed, or whose path is missing, is a
   REFUSAL naming the root, not zero results. A stale root or a skipped file answers with
   `complete: false`. `total` is an exact COUNT, independent of `limit`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

# A block longer than this is split. Phrase and NEAR match WITHIN a block, so this is also the
# widest span a NEAR query can bridge. Measured on the notes: most paragraphs are 1-10 lines.
MAX_BLOCK_LINES = 40
DEFAULT_RESCAN_SECONDS = 60
# The WAL. Measured 2026-12-03: index.sqlite3-wal had grown to 256 MB beside a 270 MB index.
# Its pages were checkpointed (SQLite does that automatically at ~1,000 pages) but the FILE
# never shrinks, so a day of rebuilds left it at its high-water mark. Tim: "maybe once an
# hour". So: a TRUNCATE checkpoint every checkpoint_seconds, plus a size cap between them.
DEFAULT_CHECKPOINT_SECONDS = 3600
WAL_SIZE_LIMIT = 64 * 1024 * 1024
MODES = ("words", "stem", "substring")
# 2 (2026-12-03): files are identified by CONTENT, `sha256`, not by (mtime, size). An index
# built under 1 has no hashes, so it is dropped and rebuilt rather than trusted.
SCHEMA_VERSION = 2


def content_sha256(data: bytes) -> str:
    """SHA-256 of the exact bytes on disk that were indexed. It claims nothing else.

    ⛔ NOT a git blob id, deliberately. A git-format hash was drafted first, and Tim asked on
    2026-12-03 what it does "for uncommitted content": nothing a plain hash does not. These notes
    are mostly uncommitted, and a field NAMED as a git object invites the reading "these bytes are
    in git", which nothing checked: a true value read against the wrong object."""
    return hashlib.sha256(data).hexdigest()


class NotesError(Exception):
    """A deliberate refusal: `what` failed, and `satisfied_when` says what would succeed."""

    def __init__(self, what: str, satisfied_when: str, error_type: str = "usage"):
        super().__init__(what)
        self.satisfied_when = satisfied_when
        self.error_type = error_type


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------- globs

def glob_to_regex(pattern: str) -> re.Pattern:
    """`**/` = any number of directories (including none), `**` = anything, `*` = anything but
    `/`, `?` = one char but `/`. Case-insensitive, because this is Windows and a pattern that
    misses `Notes/` for `notes/` would quietly under-cover. Paths are always `/`-separated."""
    p = pattern.replace("\\", "/")
    out, i = [], 0
    while i < len(p):
        if p.startswith("**/", i):
            out.append("(?:.*/)?"); i += 3
        elif p.startswith("**", i):
            out.append(".*"); i += 2
        elif p[i] == "*":
            out.append("[^/]*"); i += 1
        elif p[i] == "?":
            out.append("[^/]"); i += 1
        else:
            out.append(re.escape(p[i])); i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


# ---------------------------------------------------------------------------- config

@dataclass
class Root:
    name: str
    path: Path
    include: list[str]
    exclude: list[str] = field(default_factory=list)
    # PROSE the config DECLARES about what it deliberately leaves out (e.g. the session
    # transcripts). Served verbatim on every answer and labelled a declaration: `include` and
    # `exclude` are what actually select files, and nothing here checks this list against them.
    declared_out_of_scope: list[str] = field(default_factory=list)

    def rules(self) -> dict:
        """The file-selection rules: what `scope_digest` hashes. Paths as configured."""
        return {"name": self.name, "path": str(self.path), "include": list(self.include),
                "exclude": list(self.exclude)}

    def __post_init__(self):
        self._inc = [glob_to_regex(g) for g in self.include]
        self._exc = [glob_to_regex(g) for g in self.exclude]

    def wants(self, rel: str) -> bool:
        return any(r.match(rel) for r in self._inc) and not any(r.match(rel) for r in self._exc)

    def prunes(self, rel_dir: str) -> bool:
        # ".lake/**" matches ".lake/" because `.*` matches empty, so the whole subtree is skipped
        # without being walked. Measured: the ZeroParadox .lake holds the vendored Mathlib.
        return any(r.match(rel_dir + "/") for r in self._exc)


def scope_digest(roots: list[Root], path_glob: Optional[str]) -> str:
    """SHA-256 over the RULES that select the searched files: each root's name, path, include
    and exclude, plus any path_glob. Equal digests = the same selection rules. The query and mode
    are deliberately not in it: they decide what MATCHES, not what was SEARCHED.

    The pattern is verdictLedger's `registry_rule_digest` / `registry_scope_digest` pair: a value
    two answers can be compared on, so "did the scope move between these" is a lookup, not a
    re-reading of two config dumps."""
    obj = {"roots": sorted((r.rules() for r in roots), key=lambda d: d["name"]),
           "path_glob": path_glob}
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


def content_digest(rows: Iterable[tuple[str, str, str]]) -> str:
    """SHA-256 over every (root, path, sha256) in the searched selection, sorted. Equal digests =
    the same set of files with the same bytes. It moves when a file is added, removed, renamed or
    edited; it does not move for a timestamp-only change."""
    h = hashlib.sha256()
    for root, rel, digest in sorted(rows):
        h.update(("%s\0%s\0%s\n" % (root, rel, digest)).encode("utf-8"))
    return h.hexdigest()


def load_config(path: Path) -> tuple[list[Root], int, int]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise NotesError(
            "no roots config at %s" % path,
            "a JSON file exists at NOTESSEARCH_CONFIG (default %%LOCALAPPDATA%%\\notesSearch\\"
            "roots.json) shaped like notesSearch/config/roots.sample.json", "config")
    except (OSError, ValueError) as exc:
        raise NotesError("roots config %s could not be read: %s" % (path, exc),
                         "the file is readable UTF-8 JSON shaped like roots.sample.json",
                         "config")
    roots, seen = [], set()
    for i, r in enumerate(raw.get("roots") or []):
        if not isinstance(r, dict) or not r.get("name") or not r.get("path") or not r.get("include"):
            raise NotesError("roots[%d] lacks name, path or include" % i,
                             "every root has a unique `name`, an absolute `path` and a non-empty "
                             "`include` glob list", "config")
        if r["name"] in seen:
            raise NotesError("root name %r is used twice" % r["name"],
                             "root names are unique", "config")
        seen.add(r["name"])
        roots.append(Root(r["name"], Path(r["path"]), list(r["include"]),
                          list(r.get("exclude") or []),
                          [str(x) for x in r.get("declared_out_of_scope") or []]))
    if not roots:
        # An empty admission set is its own state, never "everything is covered".
        raise NotesError("roots config %s names no roots" % path,
                         "`roots` lists at least one root", "config")
    return (roots, int(raw.get("rescan_seconds") or DEFAULT_RESCAN_SECONDS),
            int(raw.get("checkpoint_seconds") or DEFAULT_CHECKPOINT_SECONDS))


def enclosing_git_tree(p: Path) -> Optional[Path]:
    """The nearest ancestor holding `.git` (a dir, or a file for worktrees/submodules)."""
    for d in [p, *p.parents]:
        if (d / ".git").exists():
            return d
    return None


# ---------------------------------------------------------------------------- text

def decode(data: bytes) -> tuple[str, bool]:
    """UTF-8 with the BOM stripped. A file that is not valid UTF-8 is still indexed, with
    replacement characters, and REPORTED (`decode_replaced`) rather than skipped silently."""
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    try:
        return data.decode("utf-8"), False
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="replace"), True


def blocks(text: str) -> list[tuple[int, int, str]]:
    """Maximal runs of non-blank lines, split at MAX_BLOCK_LINES: (first_line, last_line, text),
    1-based. `splitlines` treats \\r\\n, \\r and \\n alike, so CRLF files number correctly."""
    out, cur, start = [], [], 0
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip():
            if not cur:
                start = n
            cur.append(line)
            if len(cur) == MAX_BLOCK_LINES:
                out.append((start, n, "\n".join(cur))); cur = []
        elif cur:
            out.append((start, n - 1, "\n".join(cur))); cur = []
    if cur:
        out.append((start, start + len(cur) - 1, "\n".join(cur)))
    return out


_FTS_WORD = re.compile(r'"([^"]*)"|([^\s()"]+)')
_OPERATORS = {"AND", "OR", "NOT", "NEAR"}


def _token_char(ch: str) -> bool:
    """What FTS5's unicode61 tokenizer keeps: letters, numbers, private-use. Everything else,
    including `_` and every math symbol, is a separator."""
    cat = unicodedata.category(ch)
    return cat[0] in "LN" or cat == "Co"


def untokenizable_terms(query: str) -> list[str]:
    """Terms of a words/stem query that tokenize to NOTHING, so they can never match. A phrase
    counts as dead only if the whole phrase is; '"x ⊥ y"' still matches the words x y."""
    dead = []
    for phrase, bare in _FTS_WORD.findall(query):
        if phrase:
            if not any(_token_char(ch) for ch in phrase):
                dead.append('"%s"' % phrase)
            continue
        w = re.sub(r"^[\w-]+:", "", bare).strip(",^*")
        if not w or w.upper() in _OPERATORS:
            continue
        if not any(_token_char(ch) for ch in w):
            dead.append(w)
    return dead


def query_terms(query: str, mode: str) -> list[str]:
    """Best-effort terms for LOCATING the matching line inside a block. Never used to decide
    whether a block matched: FTS5 decides that. The result says `line_located` either way."""
    if mode == "substring":
        return [query.casefold()]
    terms = []
    for phrase, bare in _FTS_WORD.findall(query):
        for w in (phrase.split() if phrase else [bare]):
            w = re.sub(r"^NEAR\(|[(),^]|^[\w-]+:", "", w).rstrip("*")
            if not w or w.upper() in _OPERATORS or w.isdigit() and not phrase:
                continue
            if mode == "stem" and len(w) > 4:
                w = w[: max(4, len(w) - 3)]
            terms.append(w.casefold())
    return terms


def locate(text: str, start_line: int, terms: list[str]) -> tuple[int, bool]:
    for off, line in enumerate(text.split("\n")):
        low = line.casefold()
        if any(t in low for t in terms):
            return start_line + off, True
    return start_line, False


# ---- substring mode: whitespace-normalised, within one paragraph.
# Measured 2026-12-03 by zeroparadox-7c (round 5), re-derived here: substring compared the raw
# block, so "word-boundary `git` or `gh` and denies" missed CLAUDE.md, where a hard wrap puts
# "\n         " between "or" and "`gh`". It answered total 0, complete true, a clean scope
# block. Words mode found it, because its tokenizer never sees whitespace at all. Now any run
# of whitespace, line breaks included, is one space on BOTH sides of the comparison.
_WS = re.compile(r"\s+")


def flat_needle(query: str) -> str:
    return _WS.sub(" ", query).strip().casefold()


def flat_block(text: str) -> tuple[str, list[int]]:
    """The block as one casefolded line, each physical line's whitespace collapsed and joined
    by one space, plus the offset at which each physical line starts in that string. Blocks
    have no blank lines (see `blocks`), so every line contributes a non-empty piece."""
    pieces, starts, pos = [], [], 0
    for line in text.split("\n"):
        piece = _WS.sub(" ", line).strip().casefold()
        starts.append(pos)
        pieces.append(piece)
        pos += len(piece) + 1
    return " ".join(pieces), starts


def locate_substring(text: str, start_line: int, needle: str) -> tuple[int, bool]:
    flat, starts = flat_block(text)
    i = flat.find(flat_needle(needle))
    if i < 0:
        return start_line, False
    line = max(k for k, s in enumerate(starts) if s <= i)
    return start_line + line, True


def excerpt(text: str, needle: str, width: int = 90) -> str:
    disp = " ".join(_WS.sub(" ", l).strip() for l in text.split("\n"))
    fold, n = disp.casefold(), flat_needle(needle)
    i = fold.find(n)
    if i < 0 or len(fold) != len(disp):         # casefold changed a length: no safe brackets
        return disp[: 2 * width]
    a, b = max(0, i - width), min(len(disp), i + len(n) + width)
    return (("…" if a else "") + disp[a:i] + "[" + disp[i:i + len(n)] + "]"
            + disp[i + len(n):b] + ("…" if b < len(disp) else ""))


# ---------------------------------------------------------------------------- store

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS roots(
    name TEXT PRIMARY KEY, path TEXT NOT NULL, state TEXT NOT NULL,
    scan_started TEXT, scan_completed TEXT, scan_completed_epoch REAL,
    verified_at TEXT, verified_epoch REAL,
    files INTEGER DEFAULT 0, skipped TEXT DEFAULT '[]', last_error TEXT);
CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY, root TEXT NOT NULL, relpath TEXT NOT NULL,
    mtime_ns INTEGER NOT NULL, size INTEGER NOT NULL, sha256 TEXT NOT NULL,
    lines INTEGER NOT NULL, decode_replaced INTEGER NOT NULL, indexed_at TEXT NOT NULL,
    UNIQUE(root, relpath));
CREATE TABLE IF NOT EXISTS chunks(
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS chunks_file ON chunks(file_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_words USING fts5(
    text, content='chunks', content_rowid='id', tokenize='unicode61 remove_diacritics 0');
CREATE VIRTUAL TABLE IF NOT EXISTS fts_stem USING fts5(
    text, content='chunks', content_rowid='id', tokenize='porter unicode61 remove_diacritics 0');
"""
_FTS_TABLES = ("fts_words", "fts_stem")


class Store:
    def __init__(self, config_path: Path, db_path: Path):
        self.config_path = Path(config_path)
        self.db_path = Path(db_path).resolve()
        self.roots, self.rescan_seconds, self.checkpoint_seconds = load_config(
            self.config_path)
        self.last_checkpoint: Optional[dict] = None
        self.by_name = {r.name: r for r in self.roots}
        for r in self.roots:
            rp = r.path.resolve()
            if self.db_path == rp or rp in self.db_path.parents:
                raise NotesError(
                    "index %s is inside root %r (%s)" % (self.db_path, r.name, rp),
                    "NOTESSEARCH_DB names a path outside every indexed root: the server never "
                    "writes into what it indexes", "config")
        tree = enclosing_git_tree(self.db_path.parent)
        if tree is not None:
            raise NotesError(
                "index %s is inside the git work tree %s" % (self.db_path, tree),
                "NOTESSEARCH_DB names a path in no git work tree (default %LOCALAPPDATA%\\"
                "notesSearch\\index.sqlite3). The index holds copies of private text, and a work "
                "tree is one `git add` from a push: mcp-mayhem's .mcp-local is backed up to "
                "GitHub.", "config")
        self._scan_lock = threading.Lock()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as c:
            have = c.execute("SELECT name FROM sqlite_master WHERE name='meta'").fetchone()
            ver = have and c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if have and (not ver or ver[0] != str(SCHEMA_VERSION)):
                # An index from another schema is rebuilt, never migrated in place: its rows
                # carry no content hash, so nothing in it can claim to describe current bytes.
                for t in ("fts_words", "fts_stem", "chunks", "files", "roots", "meta"):
                    c.execute("DROP TABLE IF EXISTS %s" % t)
            c.executescript(_SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
            # A root whose configured path changed is a DIFFERENT object under the same name:
            # its old rows describe other files and must not answer for the new path.
            for r in self.roots:
                row = c.execute("SELECT path FROM roots WHERE name=?", (r.name,)).fetchone()
                if row and row[0] != str(r.path):
                    self._drop_root(c, r.name)
                if not row or row[0] != str(r.path):
                    c.execute("INSERT OR REPLACE INTO roots(name, path, state) VALUES(?,?,?)",
                              (r.name, str(r.path), "never_indexed"))
            gone = [n for (n,) in c.execute("SELECT name FROM roots")
                    if n not in self.by_name]
            for n in gone:
                self._drop_root(c, n)
                c.execute("DELETE FROM roots WHERE name=?", (n,))

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        # After a checkpoint resets the WAL, SQLite truncates the file to this size, so the
        # file is bounded between the hourly TRUNCATE checkpoints rather than only at them.
        c.execute("PRAGMA journal_size_limit=%d" % WAL_SIZE_LIMIT)
        return c

    # ------------------------------------------------------------------ indexing

    def _delete_file(self, c: sqlite3.Connection, file_id: int) -> None:
        for cid, text in c.execute("SELECT id, text FROM chunks WHERE file_id=?",
                                   (file_id,)).fetchall():
            for t in _FTS_TABLES:
                c.execute("INSERT INTO %s(%s, rowid, text) VALUES('delete', ?, ?)" % (t, t),
                          (cid, text))
        c.execute("DELETE FROM chunks WHERE file_id=?", (file_id,))
        c.execute("DELETE FROM files WHERE id=?", (file_id,))

    def _drop_root(self, c: sqlite3.Connection, name: str) -> None:
        for (fid,) in c.execute("SELECT id FROM files WHERE root=?", (name,)).fetchall():
            self._delete_file(c, fid)

    def _walk(self, root: Root) -> tuple[dict[str, tuple[int, int]], list[dict]]:
        seen, skipped = {}, []
        base = root.path
        stack = [("", base)]
        while stack:
            rel_dir, d = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError as exc:
                skipped.append({"path": rel_dir or ".", "error": str(exc)})
                continue
            for e in entries:
                rel = (rel_dir + "/" + e.name) if rel_dir else e.name
                try:
                    # Never follow links or junctions: a link out of the root would index (and
                    # report as covered) a tree nobody configured.
                    if e.is_symlink() or (hasattr(e, "is_junction") and e.is_junction()):
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if not root.prunes(rel):
                            stack.append((rel, e.path))
                    elif e.is_file(follow_symlinks=False) and root.wants(rel):
                        st = e.stat(follow_symlinks=False)
                        seen[rel] = (st.st_mtime_ns, st.st_size)
                except OSError as exc:
                    skipped.append({"path": rel, "error": str(exc)})
        return seen, skipped

    def _scan_root(self, c: sqlite3.Connection, root: Root, full: bool) -> dict:
        """A file is identified by its CONTENT (`sha256`), not its timestamp. Tim, 2026-12-03:
        "I would 100% have used a hash function to identify the files". The first version
        keyed on (mtime, size), which misses an edit that keeps both (a restore, a
        timestamp-preserving copy, two writes in one clock tick) and then reports the old text
        as complete. Measured that day over 8,852 files / 88.7 MB: stat walk 0.4 s, read+hash
        0.57 s warm and 15.4 s cold.

        So: `full` reads and hashes EVERY file (background pass, reindex(), first build) and is
        the ground truth. A quick scan (search's `fresh`) uses (mtime, size) only as a FILTER
        for what to hash, so a moved timestamp with unchanged content is not re-indexed. A
        root's `verified_at` is the last pass that hashed every file, and staleness keys to it."""
        started = _now()
        c.execute("UPDATE roots SET scan_started=? WHERE name=?", (started, root.name))
        if not root.path.is_dir():
            # Rows are KEPT (the path may be a drive that comes back) but the state refuses.
            c.execute("UPDATE roots SET state='missing', last_error=? WHERE name=?",
                      ("path is not a directory: %s" % root.path, root.name))
            return {"root": root.name, "state": "missing"}
        seen, skipped = self._walk(root)
        have = {rel: (fid, m, s, b) for fid, rel, m, s, b in c.execute(
            "SELECT id, relpath, mtime_ns, size, sha256 FROM files WHERE root=?",
            (root.name,))}
        removed = [have[r][0] for r in have.keys() - seen.keys()]
        for fid in removed:
            self._delete_file(c, fid)
        changed = hashed = touched = stat_blind = trusted = 0
        stamp = _now()
        for rel, (mtime, size) in seen.items():
            old = have.get(rel)
            stat_same = bool(old) and old[1] == mtime and old[2] == size
            if stat_same and not full:
                trusted += 1                          # not hashed: verified_at will say so
                continue
            try:
                with open(root.path / rel, "rb") as fh:     # the ONLY access to a source file
                    data = fh.read()
            except OSError as exc:
                # The old rows (if any) stay, and the skip is reported: `complete` goes false.
                skipped.append({"path": rel, "error": str(exc)})
                continue
            hashed += 1
            digest = content_sha256(data)
            if old and old[3] == digest:
                if not stat_same:                      # timestamp moved, content did not
                    c.execute("UPDATE files SET mtime_ns=?, size=? WHERE id=?",
                              (mtime, size, old[0]))
                    touched += 1
                continue
            if stat_same:
                stat_blind += 1                        # the case (mtime, size) cannot see
            text, replaced = decode(data)
            if old:
                self._delete_file(c, old[0])
            cur = c.execute(
                "INSERT INTO files(root, relpath, mtime_ns, size, sha256, lines, "
                "decode_replaced, indexed_at) VALUES(?,?,?,?,?,?,?,?)",
                (root.name, rel, mtime, size, digest, len(text.splitlines()), int(replaced),
                 stamp))
            fid = cur.lastrowid
            for a, b, t in blocks(text):
                cid = c.execute("INSERT INTO chunks(file_id, start_line, end_line, text) "
                                "VALUES(?,?,?,?)", (fid, a, b, t)).lastrowid
                for tbl in _FTS_TABLES:
                    c.execute("INSERT INTO %s(rowid, text) VALUES(?,?)" % tbl, (cid, t))
            changed += 1
        files = c.execute("SELECT COUNT(*) FROM files WHERE root=?", (root.name,)).fetchone()[0]
        now, epoch = _now(), time.time()
        c.execute("UPDATE roots SET state='indexed', scan_completed=?, scan_completed_epoch=?, "
                  "files=?, skipped=?, last_error=NULL WHERE name=?",
                  (now, epoch, files, json.dumps(skipped), root.name))
        # Verified = every file seen was HASHED this pass. A quick scan that trusted no stat
        # (a first build, or everything changed) earns it too; one that trusted any does not.
        verified = trusted == 0
        if verified:
            c.execute("UPDATE roots SET verified_at=?, verified_epoch=? WHERE name=?",
                      (now, epoch, root.name))
        return {"root": root.name, "state": "indexed", "full": full, "verified": verified,
                "files": files, "hashed": hashed, "changed": changed, "touched": touched,
                "stat_blind": stat_blind, "removed": len(removed), "skipped": len(skipped)}

    def scan(self, names: Optional[Iterable[str]] = None, wait: float = 600,
             full: bool = True) -> list[dict]:
        """`full` (default) hashes every file; `full=False` hashes only files whose (mtime,
        size) moved. One transaction per root, so a reader sees a root either before or after a
        scan, never half of one."""
        targets = [self.by_name[n] for n in names] if names else self.roots
        if not self._scan_lock.acquire(timeout=wait):
            raise NotesError("another scan is still running (first build of a large root)",
                             "retry in a minute; status() shows each root's state",
                             "unavailable")
        try:
            out = []
            with self._connect() as c:
                for r in targets:
                    try:
                        out.append(self._scan_root(c, r, full))
                        c.commit()
                    except Exception as exc:          # one bad root must not hide the others
                        c.rollback()
                        c.execute("UPDATE roots SET state='error', last_error=? WHERE name=?",
                                  (repr(exc), r.name))
                        c.commit()
                        out.append({"root": r.name, "state": "error", "error": repr(exc)})
            return out
        finally:
            self._scan_lock.release()

    def wal_bytes(self) -> int:
        w = Path(str(self.db_path) + "-wal")
        return w.stat().st_size if w.exists() else 0

    def checkpoint(self, wait: float = 60) -> dict:
        """Fold the WAL into the main file and TRUNCATE the WAL to zero bytes.

        Data is already COMMITTED before this runs (each scan commits per root); this is
        housekeeping of the side file, not durability. Taken under the scan lock so it never
        races our own writer. A reader holding a snapshot can still block the TRUNCATE: SQLite
        then reports busy, nothing is lost, and the caller retries on the next rescan tick."""
        before = self.wal_bytes()
        if not self._scan_lock.acquire(timeout=wait):
            out = {"state": "busy", "reason": "a scan held the lock", "at": _now(),
                   "wal_bytes_before": before, "wal_bytes_after": before}
            self.last_checkpoint = out
            return out
        try:
            with self._connect() as c:
                # ⚠ SHORT busy timeout, not the connection's 30 s. Measured 2026-12-03: a reader
                # holding a snapshot made the TRUNCATE wait the full 30 s, holding the scan lock,
                # so every search's fresh scan stalled behind housekeeping. Busy is a fine answer:
                # it is retried on the next tick.
                c.execute("PRAGMA busy_timeout=2000")
                busy, log_frames, done = c.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            self._scan_lock.release()
        out = {"state": "busy" if busy else "done", "at": _now(), "log_frames": log_frames,
               "checkpointed_frames": done, "wal_bytes_before": before,
               "wal_bytes_after": self.wal_bytes()}
        if busy:
            out["reason"] = "a reader held a snapshot; retried on the next rescan"
        self.last_checkpoint = out
        return out

    def run_background(self, stop: threading.Event) -> None:
        # The first checkpoint follows the first scan, so a WAL left large by an earlier run
        # is cleared at startup rather than an hour later.
        next_ckpt = time.monotonic()
        while not stop.is_set():
            try:
                self.scan(wait=0, full=True)
            except NotesError:
                pass                                   # a query-triggered scan holds the lock
            if time.monotonic() >= next_ckpt:
                try:
                    done = self.checkpoint(wait=5)["state"] == "done"
                except sqlite3.Error as exc:
                    self.last_checkpoint = {"state": "error", "error": repr(exc), "at": _now(),
                                            "wal_bytes_before": self.wal_bytes(),
                                            "wal_bytes_after": self.wal_bytes()}
                    done = False
                # A blocked checkpoint is retried on the next tick, not an hour later.
                next_ckpt = time.monotonic() + (self.checkpoint_seconds if done else 0)
            stop.wait(self.rescan_seconds)

    # ------------------------------------------------------------------ reading

    def coverage(self, c: sqlite3.Connection, names: list[str]) -> dict:
        stale_after = max(3 * self.rescan_seconds, 300)
        out = {}
        for n in names:
            state, completed, verified, vepoch, files, skipped, err = c.execute(
                "SELECT state, scan_completed, verified_at, verified_epoch, files, skipped, "
                "last_error FROM roots WHERE name=?", (n,)).fetchone()
            # Stale keys to the last HASH pass, not the last scan: a quick scan trusts
            # timestamps, so it cannot vouch for content.
            if state == "indexed" and (not vepoch or time.time() - vepoch > stale_after):
                state = "stale"
            r = self.by_name[n]
            out[n] = {"state": state, "as_of": completed, "verified_at": verified, "files": files,
                      "skipped": len(json.loads(skipped or "[]")), "path": str(r.path),
                      "include": list(r.include), "exclude": list(r.exclude),
                      "declared_out_of_scope": list(r.declared_out_of_scope)}
            if err:
                out[n]["error"] = err
        return out

    def _resolve_roots(self, roots: Optional[list[str]]) -> list[str]:
        if not roots:
            return [r.name for r in self.roots]
        unknown = [n for n in roots if n not in self.by_name]
        if unknown:
            raise NotesError("unknown root(s): %s" % ", ".join(unknown),
                             "`roots` names only configured roots: %s"
                             % ", ".join(self.by_name), "usage")
        return list(roots)

    def _searched(self, names: list[str], cov: dict, path_glob: Optional[str],
                  rows: list[tuple]) -> dict:
        """WHAT WAS SEARCHED, WHEN: on every answer, so a "not located" can quote its scope.

        Tim, 2026-12-03, after the ZeroParadox session pointed out that every one of its own
        "not found" claims names what was searched and when: "This mCP server needs to be
        stating ... exactly the scope of what we're including in the index." Same shape as
        gitRobot's `passed_prices` (the answer states what it prices) and verdictLedger's
        scope/rule digest pair (a value two answers can be compared on).

        Generated from the same rows the query ran against, never hand-written, so the
        statement cannot drift from what was actually searched."""
        parts = []
        for n in names:
            v = cov[n]
            parts.append("%s = %s, include %s, exclude %s (%d files indexed in this root, content "
                         "hashed %s)"
                         % (n, v["path"], v["include"], v["exclude"] or "none", v["files"],
                            v["verified_at"] or "NEVER"))
        declared = ["%s: %s" % (n, d) for n in names for d in cov[n]["declared_out_of_scope"]]
        stmt = "Searched %d files%s, in %s. Not searched: any file outside those include " \
               "patterns, matching an exclude, or outside those paths." % (
                   len(rows), " selected by path_glob %r" % path_glob if path_glob else "",
                   "; ".join(parts))
        if declared:
            stmt += " Declared out of scope (config prose, not checked here): %s." \
                    % "; ".join(declared)
        # Searched, but not faithfully: bytes that are not UTF-8 were replaced with U+FFFD, so
        # a literal there can fail to match. Measured 2026-12-03 by zeroparadox-7c: status()
        # said 11 such files while every searched block read clean.
        replaced = sorted("%s/%s" % (r[0], r[1]) for r in rows if r[3])
        if replaced:
            stmt += (" %d of the searched files are not valid UTF-8 and were indexed with "
                     "replacement characters, so a match in their undecodable bytes can be "
                     "missed: %s%s." % (len(replaced), "; ".join(replaced[:20]),
                                        "; …" if len(replaced) > 20 else ""))
        return {"statement": stmt, "files_searched": len(rows), "roots": list(names),
                "path_glob": path_glob, "decode_replaced": len(replaced),
                "decode_replaced_paths": replaced[:200],
                "scope_digest": scope_digest([self.by_name[n] for n in names], path_glob),
                "content_digest": content_digest(r[:3] for r in rows)}

    def search(self, query: str, mode: str = "words", roots: Optional[list[str]] = None,
               path_glob: Optional[str] = None, limit: int = 20, offset: int = 0,
               group_by_file: bool = False, fresh: bool = True) -> dict:
        if mode not in MODES:
            raise NotesError("mode %r is not one of %s" % (mode, ", ".join(MODES)),
                             "mode is 'words' (default), 'stem' or 'substring'", "usage")
        if not query or not query.strip():
            raise NotesError("empty query", "`query` is non-empty", "usage")
        if not 0 <= limit <= 1000 or offset < 0:
            raise NotesError("limit %d / offset %d out of range" % (limit, offset),
                             "0 <= limit <= 1000 and offset >= 0", "usage")
        names = self._resolve_roots(roots)
        if fresh:
            # Quick: hashes what moved. A cold full pass over ~115 MB can take ~20 s, so the
            # wait covers one background pass finishing rather than refusing behind it.
            self.scan(names, wait=60, full=False)
        with self._connect() as c:
            # ONE READ SNAPSHOT for coverage, the scope rows and the query. In WAL mode a
            # background scan can commit between statements, and the `searched` block must
            # describe the exact rows the counts came from, not a later state.
            c.execute("BEGIN")
            cov = self.coverage(c, names)
            bad = {n: v["state"] for n, v in cov.items() if v["state"] in
                   ("never_indexed", "missing", "error")}
            if bad:
                # NOT an empty result: these roots have no answer to give.
                raise NotesError(
                    "root(s) cannot answer: %s" % ", ".join("%s=%s" % kv for kv in bad.items()),
                    "every requested root reads `indexed` in status(): a never_indexed root needs "
                    "its first scan to finish, a missing one its path to exist, an error one the "
                    "error in status() fixed. Or pass `roots` without them.",
                    "unavailable" if set(bad.values()) == {"never_indexed"} else "config")

            glob_rx = glob_to_regex(path_glob) if path_glob else None
            c.create_function("pathok", 1, lambda p: 1 if glob_rx.match(p) else 0,
                              deterministic=True)
            where = ["f.root IN (%s)" % ",".join("?" * len(names))]
            args: list = list(names)
            glob_files = None
            if glob_rx:
                where.append("pathok(f.relpath)")
                # A glob that selects NO file cannot say "not found": it never looked. Measured
                # 2026-12-03 by zeroparadox-7c: "notes/tim_ruling_*.md" (the files are
                # tim_rulings_*) returned total 0, complete true, the same as a true miss.
                glob_files = c.execute(
                    "SELECT COUNT(*) FROM files f WHERE " + " AND ".join(where),
                    args).fetchone()[0]
                if glob_files == 0:
                    raise NotesError(
                        "path_glob %r matches no indexed file in roots %s"
                        % (path_glob, ", ".join(names)),
                        "path_glob selects at least one indexed file. It is matched against the "
                        "path relative to its root, '/'-separated, case-insensitive; '*' stays "
                        "inside one folder and '**/' crosses folders. Check the spelling, and "
                        "that the file type is in the root's `include` (status() lists it).",
                        "usage")
            scope_rows = c.execute(
                "SELECT f.root, f.relpath, f.sha256, f.decode_replaced FROM files f WHERE "
                + " AND ".join(where),
                args).fetchall()
            needle = query.strip()
            if mode != "substring":
                dead = untokenizable_terms(needle)
                if dead:
                    # Measured 2026-12-03 by zeroparadox-7c: "⊥" over zp-lean gave 0 in words
                    # mode and 1051 in substring mode. The tokenizer drops a term with no letter
                    # or digit, so the query asked about nothing and answered "none".
                    raise NotesError(
                        "%s mode cannot match %s: it contains no letter or digit, and the word "
                        "index drops such characters" % (mode, ", ".join(map(repr, dead))),
                        "every term in a words/stem query has a letter or digit; search symbols "
                        "such as ⊥ or → with mode='substring'", "usage")
            if mode == "substring":
                folded = flat_needle(needle)
                c.create_function("hit", 1, lambda t: 1 if folded in flat_block(t)[0] else 0,
                                  deterministic=True)
                src = "chunks c JOIN files f ON f.id = c.file_id"
                where.insert(0, "hit(c.text)")
                rank, snip = "f.root, f.relpath, c.start_line", "c.text"
                qargs: list = []
            else:
                tbl = "fts_words" if mode == "words" else "fts_stem"
                src = ("%s JOIN chunks c ON c.id = %s.rowid JOIN files f ON f.id = c.file_id"
                       % (tbl, tbl))
                where.insert(0, "%s MATCH ?" % tbl)
                rank = "bm25(%s), f.relpath, c.start_line" % tbl
                snip = "snippet(%s, 0, '[', ']', '…', 24)" % tbl
                qargs = [needle]
            sql_where = " WHERE " + " AND ".join(where)
            try:
                total, total_files = c.execute(
                    "SELECT COUNT(*), COUNT(DISTINCT c.file_id) FROM " + src + sql_where,
                    qargs + args).fetchone()
                if group_by_file:
                    rows = c.execute(
                        "SELECT f.root, f.relpath, COUNT(*), MIN(c.start_line), f.sha256 FROM "
                        + src
                        + sql_where + " GROUP BY f.id ORDER BY COUNT(*) DESC, f.relpath "
                        "LIMIT ? OFFSET ?", qargs + args + [limit, offset]).fetchall()
                else:
                    rows = c.execute(
                        "SELECT f.root, f.relpath, c.start_line, c.end_line, c.text, " + snip
                        + ", f.sha256 FROM " + src + sql_where + " ORDER BY " + rank + " LIMIT ? OFFSET ?",
                        qargs + args + [limit, offset]).fetchall()
            except sqlite3.OperationalError as exc:
                raise NotesError(
                    "query rejected by FTS5: %s" % exc,
                    "the query is FTS5 syntax: bare words are ANDed; \"exact phrase\"; "
                    "NEAR(a b, 10); prefix*; OR / NOT in capitals. A word with a hyphen or other "
                    "punctuation goes in double quotes (\"first-steps\"). For a literal string or "
                    "a math symbol like ⊥ use mode='substring'.", "usage")

        terms = query_terms(needle, mode)
        results = []
        for row in rows:
            root, rel = row[0], row[1]
            item = {"root": root, "path": rel,
                    "abs_path": str(self.by_name[root].path / rel),
                    "sha256": row[-1]}
            if group_by_file:
                item.update(blocks=row[2], first_line=row[3])
            else:
                line, located = (locate_substring(row[4], row[2], needle) if mode == "substring"
                                 else locate(row[4], row[2], terms))
                item.update(line=line, line_located=located, block=[row[2], row[3]],
                            snippet=excerpt(row[4], needle) if mode == "substring"
                            else row[5].replace("\n", " "))
            results.append(item)
        complete = all(v["state"] == "indexed" and v["skipped"] == 0 for v in cov.values())
        return {"query": needle, "mode": mode, "unit": "files" if group_by_file else "blocks",
                "glob_files": glob_files,
                "total": total, "total_files": total_files, "returned": len(results),
                "offset": offset,
                "truncated": max(0, (total_files if group_by_file else total)
                                 - offset - len(results)),
                "results": results, "complete": complete, "coverage": cov,
                "searched": self._searched(names, cov, path_glob, scope_rows)}

    def status(self) -> dict:
        names = [r.name for r in self.roots]
        with self._connect() as c:
            c.execute("BEGIN")
            cov = self.coverage(c, names)
            skipped = {n: json.loads(s or "[]")[:50] for n, s in
                       c.execute("SELECT name, skipped FROM roots")}
            replaced = c.execute("SELECT COUNT(*) FROM files WHERE decode_replaced").fetchone()[0]
            chunks = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            rows = c.execute("SELECT root, relpath, sha256, decode_replaced FROM files").fetchall()
        for n, v in cov.items():
            v["skipped_entries"] = skipped.get(n, [])
        return {"roots": cov, "searched": self._searched(names, cov, None, rows),
                "index_path": str(self.db_path),
                "index_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
                "config_path": str(self.config_path), "rescan_seconds": self.rescan_seconds,
                "wal_bytes": self.wal_bytes(), "wal_size_limit": WAL_SIZE_LIMIT,
                "checkpoint_seconds": self.checkpoint_seconds,
                "last_checkpoint": self.last_checkpoint or {"state": "never"},
                "blocks": chunks, "files_decode_replaced": replaced,
                "max_block_lines": MAX_BLOCK_LINES, "modes": list(MODES)}
