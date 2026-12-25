"""The index: which file contents sit at which path in which pinned version, and their words.

Identity is (repo, full commit id, path) -> git blob id. Contents are indexed ONCE per blob, so
versions and forks that share a file share its index rows. The text itself is not stored here:
lines are read from the local git copy, and if that copy is gone every row still names the repo,
commit, path and blob id needed to fetch the file again (Tim, 2026-12-24).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from repos_core import decls
from repos_core.gitstore import GitStore, REF_RE, REPO_RE, RepoError, SHA_RE, SHORT_RE

SCHEMA_VERSION = 1
TEXT_EXT = (".lean", ".agda", ".lagda", ".md", ".v", ".thy", ".mm", ".tex", ".txt", ".rst")
MAX_BYTES = 60_000_000
# A file over this is indexed in pieces. One row per file is useless for Metamath's set.mm:
# at about 50 MB it contains nearly every word, so it would match every query.
SPLIT_BYTES = 262_144
SPLIT_LINES = 200
COMMIT_BLOBS = 4000
MIN_FREE_BYTES = 20_000_000_000
MAX_COPY_BYTES = 20_000_000_000         # the git copies only, never the index (Tim, 2026-12-24)
TRIM_RETRY_SECONDS = 3600
MAX_LIMIT = 100
MAX_SCAN_FILES = 60_000                 # read one by one for a line or declaration search
SCAN_SECONDS = 40
SCAN_PROCESSES = max(1, min(8, (os.cpu_count() or 2) // 2))
MAX_READ_LINES = 2000
MAX_READ_CHARS = 200_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS repos(id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS versions(
    id INTEGER PRIMARY KEY, repo_id INTEGER NOT NULL, sha TEXT NOT NULL, state TEXT NOT NULL,
    committed_at TEXT, indexed_at TEXT, files INTEGER, text_files INTEGER,
    UNIQUE(repo_id, sha));
CREATE TABLE IF NOT EXISTS labels(
    version_id INTEGER NOT NULL, label TEXT NOT NULL, added_at TEXT NOT NULL,
    PRIMARY KEY(version_id, label));
CREATE TABLE IF NOT EXISTS requests(
    id INTEGER PRIMARY KEY, repo TEXT NOT NULL COLLATE NOCASE, ref TEXT NOT NULL, label TEXT,
    state TEXT NOT NULL, sha TEXT, error TEXT, error_type TEXT, requested_at TEXT NOT NULL,
    finished_at TEXT);
CREATE TABLE IF NOT EXISTS blobs(
    id INTEGER PRIMARY KEY, oid TEXT NOT NULL UNIQUE, bytes INTEGER, lines INTEGER,
    state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS units(
    id INTEGER PRIMARY KEY, blob_id INTEGER NOT NULL, first INTEGER NOT NULL, last INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS files(
    version_id INTEGER NOT NULL, path TEXT NOT NULL, blob_id INTEGER NOT NULL,
    PRIMARY KEY(version_id, path)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS files_blob ON files(blob_id);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(
    text, names, content='', tokenize='unicode61 remove_diacritics 2');
"""

# ⚠ TWO STEPS, NOT ONE PATTERN. `\w*[a-z][A-Z]\w*` is quadratic in the length of a word that has
# no hump, and `re` holds the interpreter lock throughout. Measured 2026-12-24: a Busy Beaver
# proof with 28 distinct words over 5,000 characters, the longest 33,577, froze the whole server for
# over a minute, and the supervisor restarted it mid-load.
_WORD = re.compile(r"\w+")
_HUMP = re.compile(r"[a-z][A-Z]")
_PARTS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_A-Za-z]+")
_TOKEN = re.compile(r'"[^"]*"\*?|[()]|[^\s()"]+')


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s)
                   if not unicodedata.combining(c)).casefold()


def split_name(name: str) -> str:
    return " ".join(_PARTS.findall(name))


def names_of(text: str) -> str:
    """Every camelCase identifier once, split into its parts IN ORDER, so the phrase "one sided
    shift" finds `oneSidedShift`. The separator word stops a phrase running into the next name."""
    return " zqzq ".join(split_name(n) for n in dict.fromkeys(_WORD.findall(text))
                         if _HUMP.search(n))


def fts_query(q: str) -> tuple[str, list[str]]:
    """(FTS5 query, plain words for locating lines). A bare word holding punctuation is quoted,
    so `Foo.bar` and `one-sided` are searched instead of being a syntax error."""
    if q.count('"') % 2:
        raise RepoError("the query has an unclosed quotation mark", "quotation marks are paired")
    out, words, toks, negated = [], [], _TOKEN.findall(q), False
    for i, t in enumerate(toks):
        if t in ("AND", "OR", "NOT", "(", ")"):
            out.append(t)
            negated = t == "NOT"
            continue
        near = t == "NEAR" and i + 1 < len(toks) and toks[i + 1] == "("
        if near or (re.fullmatch(r",|\d+", t) and "NEAR" in out):
            out.append(t)
            continue
        if not t.startswith('"') and not re.fullmatch(r"\w+\*?,?", t):
            star = "*" if t.endswith("*") else ""
            t = '"%s"%s' % (t.rstrip("*"), star)
        out.append(t)
        if not negated:
            words += re.findall(r"[^\W_]+", t)
        negated = False
    if not words:
        raise RepoError("the query has no word to look for", "query holds at least one word")
    return " ".join(out), [fold(w) for w in dict.fromkeys(words)]


def best_lines(lines: list[str], first: int, words: list[str], n: int = 4) -> list[dict]:
    scored = []
    for k, line in enumerate(lines):
        f = fold(line)
        s = sum(w in f for w in words)
        if s:
            scored.append((-s, k))
    keep = sorted(k for _, k in sorted(scored)[:n])
    return [{"line": first + k, "text": lines[k].strip()[:240]} for k in keep]


class TooManyFiles(RepoError):
    """A scan that would read more than MAX_SCAN_FILES."""


class Index:
    def __init__(self, db_path: Path, git: GitStore, min_free: int = MIN_FREE_BYTES,
                 max_copies: int = MAX_COPY_BYTES):
        self.db_path = Path(db_path)
        self.git = git
        self.min_free = min_free
        self.max_copies = max_copies
        self._trim_after = 0.0
        for d in git.copies.glob("*.dropped"):      # a removal cut off by a restart
            git._rmtree(d)
        self.wake = threading.Event()
        self._counts: dict = {}
        self._tally: dict = {}                       # version id -> {(extension, state): files}
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as c, c:
            c.executescript(_SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
            have = c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0]
            if have != str(SCHEMA_VERSION):
                raise RepoError("index %s has schema %s, this server needs %d"
                                % (self.db_path, have, SCHEMA_VERSION),
                                "REPOSEARCH_DB names a new file, or the index is rebuilt", "config")
            # A request cut off by a restart is run again: indexing resumes from what committed.
            c.execute("UPDATE requests SET state='queued' WHERE state='running'")

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=60)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA journal_size_limit=67108864")
        c.execute("PRAGMA temp_store=MEMORY")
        return c

    # ---------------------------------------------------------------- adding

    def add_versions(self, items: list[dict]) -> dict:
        if not 1 <= len(items) <= 500:
            raise RepoError("%d versions in one call" % len(items), "1 to 500 versions are given")
        bad = []
        for i, it in enumerate(items):
            if not REPO_RE.fullmatch(it["repo"]):
                bad.append("item %d: repo %r is not owner/name" % (i, it["repo"]))
            if not REF_RE.fullmatch(it["ref"]):
                bad.append("item %d: ref %r is not a commit id, branch or tag" % (i, it["ref"]))
        if bad:
            raise RepoError("nothing was queued: " + "; ".join(bad),
                            "every item has repo 'owner/name' and ref (commit id, branch or tag)",
                            "validation")
        out = []
        with closing(self._connect()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            for it in items:
                repo, ref, label = it["repo"], it["ref"], it.get("label")
                row = c.execute("SELECT id FROM requests WHERE repo=? AND ref=? AND label IS ? "
                                "AND state IN ('queued','running')", (repo, ref, label)).fetchone()
                rid = row[0] if row else c.execute(
                    "INSERT INTO requests(repo, ref, label, state, requested_at) "
                    "VALUES(?,?,?,'queued',?)", (repo, ref, label, _now())).lastrowid
                out.append({"request": rid, "repo": repo, "ref": ref})
        self.wake.set()
        return {"queued": out, "note": "runs in the background; status() lists each outcome"}

    def count_ahead(self) -> None:
        """Count each version's files once, by type, for searches without a path_glob or with a
        plain `*.ext`. Also brings those parts of the index into memory."""
        exts = sorted({*TEXT_EXT, *decls.EXTENSIONS}, key=len, reverse=True)
        # `X.MD` is searchable but `*.md` does not match it: marked, so only the first counts it.
        kinds = " ".join(["WHEN f.path GLOB '*%s' THEN '%s'" % (e, e) for e in exts] +
                         ["WHEN lower(f.path) GLOB '*%s' THEN '%s~'" % (e, e) for e in exts])
        with closing(self._connect()) as c:
            for (vid,) in c.execute("SELECT id FROM versions WHERE state='indexed'").fetchall():
                if vid not in self._tally:
                    self._tally[vid] = {(e, s): n for e, s, n in c.execute(
                        "SELECT CASE %s ELSE '' END, b.state, count(*) FROM files f JOIN blobs b ON "
                        "b.id=f.blob_id WHERE f.version_id=? GROUP BY 1, 2" % kinds, (vid,))}

    def run_background(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.wake.clear()
            try:
                self.count_ahead()
                worked = self.run_one()
            except Exception:                       # noqa: BLE001 - e.g. database busy: retry
                worked = False
            if not worked:
                self.wake.wait(30)

    def _trim_copies(self) -> int:
        """Bring the copies under their limit; returns the bytes still over it. Largest first, so
        the fewest repositories lose their copy. One that upstream no longer supplies in full is
        kept: it may be the last there is. The index is untouched, so every file stays findable."""
        sizes = self.git.sizes()
        over = sum(sizes.values()) - self.max_copies
        if over <= 0 or time.monotonic() < self._trim_after:
            return max(over, 0)
        with closing(self._connect()) as c:
            held: dict = {}
            for repo, sha in c.execute("SELECT r.name, v.sha FROM versions v JOIN repos r ON "
                                       "r.id=v.repo_id"):
                held.setdefault(self.git.dir(repo), (repo, []))[1].append(sha)
        # Leftovers of a download that never finished go first: no version depends on them.
        for d in sorted(sizes, key=lambda d: (d in held, -sizes[d])):
            if over <= 0:
                break
            if (d not in held or self.git.upstream_has(*held[d])) and self.git.drop(d):
                over -= sizes[d]
        if over > 0:                                # do not ask GitHub again every 30 seconds
            self._trim_after = time.monotonic() + TRIM_RETRY_SECONDS
        return max(over, 0)

    def run_one(self) -> bool:
        """Run the oldest queued request. False when there is nothing it can do now."""
        over = self._trim_copies()
        with closing(self._connect()) as c:
            row = c.execute("SELECT id, repo, ref, label FROM requests WHERE state='queued' "
                            "ORDER BY id LIMIT 1").fetchone()
            if not row:
                return False
            rid, repo, ref, label = row
            free = shutil.disk_usage(self.db_path.parent).free
            if free < self.min_free or over:
                why = ("%.0f GB free on disk, needs %.0f" % (free / 1e9, self.min_free / 1e9)
                       if not over else "copies are %.1f GB over their %.0f GB limit and none can "
                       "safely be removed" % (over / 1e9, self.max_copies / 1e9))
                with c:
                    c.execute("UPDATE requests SET error=?, error_type='unavailable' WHERE id=?",
                              ("waiting: " + why, rid))
                return False
            with c:
                c.execute("UPDATE requests SET state='running', error=NULL, error_type=NULL "
                          "WHERE id=?", (rid,))
            try:
                sha = self._held_prefix(c, repo, ref) or self.git.resolve(repo, ref)
                labels = [l for l in (label, None if ref == sha else
                          ref if SHORT_RE.fullmatch(ref) else "%s on %s" % (ref, _now()[:10])) if l]
                self._index_version(c, repo, sha, labels)
                done = ("done", sha, None, None)
            except RepoError as exc:
                c.rollback()
                done = ("failed", None, str(exc), exc.error_type)
            except Exception as exc:                # noqa: BLE001 - reported on the request
                c.rollback()
                done = ("failed", None, "%s: %s" % (type(exc).__name__, exc), "unavailable")
            with c:
                c.execute("UPDATE requests SET state=?, sha=?, error=?, error_type=?, "
                          "finished_at=? WHERE id=?", (*done, _now(), rid))
        return True

    def _held_prefix(self, c, repo: str, ref: str) -> Optional[str]:
        if not SHORT_RE.fullmatch(ref):
            return None
        rows = c.execute("SELECT v.sha FROM versions v JOIN repos r ON r.id=v.repo_id WHERE "
                         "r.name=? AND v.sha GLOB ? AND v.state='indexed'",
                         (repo, ref + "*")).fetchall()
        return rows[0][0] if len(rows) == 1 else None

    def _index_version(self, c, repo: str, sha: str, labels: list[str]) -> None:
        with c:
            c.execute("INSERT OR IGNORE INTO repos(name) VALUES(?)", (repo,))
            repo_id = c.execute("SELECT id FROM repos WHERE name=?", (repo,)).fetchone()[0]
        row = c.execute("SELECT id, state FROM versions WHERE repo_id=? AND sha=?",
                        (repo_id, sha)).fetchone()
        if not row or row[1] != "indexed":
            tree = self.git.fetch_tree(repo, sha)
            date = self.git.commit_date(repo, sha)
            text = {o for p, o in tree if p.lower().endswith(TEXT_EXT)}
            # 'not_text_type' is about the PATH it was seen at; the same bytes can now be a .txt.
            with c:
                c.execute("CREATE TEMP TABLE IF NOT EXISTS want(oid TEXT PRIMARY KEY)")
                c.execute("DELETE FROM want")
                c.executemany("INSERT INTO want VALUES(?)", ((o,) for o in text))
            todo = [o for (o,) in c.execute(
                "SELECT w.oid FROM want w LEFT JOIN blobs b ON b.oid=w.oid "
                "WHERE b.oid IS NULL OR b.state='not_text_type' ORDER BY w.oid")]
            # Every text file is fetched, not just the new ones: another repo may have indexed
            # the same contents, but THIS repo's copy must be able to show its lines.
            self.git.fetch_blobs(repo, text)
            self._index_blobs(c, repo, todo)
            with c:
                vid = c.execute(
                    "INSERT INTO versions(repo_id, sha, state, committed_at, indexed_at, files, "
                    "text_files) VALUES(?,?,'indexed',?,?,?,?) RETURNING id",
                    (repo_id, sha, date, _now(), len(tree),
                     sum(p.lower().endswith(TEXT_EXT) for p, _ in tree))).fetchone()[0]
                c.executemany("INSERT OR IGNORE INTO blobs(oid, state) VALUES(?, 'not_text_type')",
                              ((o,) for _, o in tree))
                c.executemany("INSERT INTO files SELECT ?, ?, id FROM blobs WHERE oid=?",
                              ((vid, p, o) for p, o in tree))
        else:
            vid = row[0]
        with c:
            c.executemany("INSERT OR IGNORE INTO labels VALUES(?,?,?)",
                          ((vid, l, _now()) for l in labels))

    def _index_blobs(self, c, repo: str, oids: list[str]) -> None:
        """Committed in batches: a blob with no file row is invisible to every search, so a
        half-indexed version never answers, and a restart resumes instead of starting over."""
        n = 0
        # A file seen before under an unsearched type changes the counts of OTHER versions.
        # Cleared before anything commits, so a search can never pair new contents with old counts.
        if any(c.execute("SELECT 1 FROM blobs WHERE oid=?", (o,)).fetchone() for o in oids):
            self._tally.clear()
        c.execute("BEGIN")
        for oid, data in self.git.read_blobs(repo, oids):
            if data is None:
                raise RepoError("%s vanished from the local copy of %s" % (oid, repo),
                                "the same request, retried", "unavailable")
            state = ("too_large" if len(data) > MAX_BYTES else
                     "binary" if b"\0" in data[:8192] else "indexed")
            text = data.decode("utf-8", "replace") if state == "indexed" else ""
            lines = text.split("\n")
            c.execute("INSERT INTO blobs(oid, bytes, lines, state) VALUES(?,?,?,?) ON CONFLICT(oid)"
                      " DO UPDATE SET bytes=excluded.bytes, lines=excluded.lines, "
                      "state=excluded.state", (oid, len(data), len(lines), state))
            if state == "indexed":
                bid = c.execute("SELECT id FROM blobs WHERE oid=?", (oid,)).fetchone()[0]
                step = SPLIT_LINES if len(data) > SPLIT_BYTES else len(lines)
                for k in range(0, len(lines), step):
                    part = lines[k:k + step]
                    body = "\n".join(part)
                    uid = c.execute("INSERT INTO units(blob_id, first, last) VALUES(?,?,?)",
                                    (bid, k + 1, k + len(part))).lastrowid
                    c.execute("INSERT INTO words(rowid, text, names) VALUES(?,?,?)",
                              (uid, body, names_of(body)))
            n += 1
            if n % COMMIT_BLOBS == 0:
                c.commit()
                c.execute("BEGIN")
        c.commit()

    # ---------------------------------------------------------------- reading

    def _unavailable(self, c, repo: Optional[str] = None) -> list[dict]:
        """Versions asked for that upstream did not supply, latest attempt each. Kept because a
        citation to something that has vanished is a fact worth answering with."""
        return [dict(zip(("repo", "ref", "label", "as_of", "reason"), r)) for r in c.execute(
            "SELECT repo, ref, label, finished_at, error FROM requests q WHERE state='failed' AND "
            "(? IS NULL OR repo=?) AND NOT EXISTS (SELECT 1 FROM requests d WHERE d.repo=q.repo "
            "AND d.ref=q.ref AND d.id>q.id) ORDER BY repo, ref", (repo, repo))]

    def _refuse_unavailable(self, c, repo: str, commit: str) -> None:
        for u in self._unavailable(c, repo) if len(commit) >= 7 else ():
            if u["ref"].startswith(commit.lower()) or commit.lower().startswith(u["ref"]):
                raise RepoError(
                    "%s@%s was requested and was not available as of %s: %s"
                    % (u["repo"], u["ref"], u["as_of"], u["reason"]),
                    "upstream supplies it again and add_versions is called for it", "unavailable")

    def _select(self, c, repos: Optional[list[str]], versions: Optional[list[str]]) -> list[tuple]:
        """[(version id, repo, sha)] the caller asked for. An unknown name is a REFUSAL: a
        search over nothing must never read as "not found"."""
        rows = c.execute("SELECT v.id, r.name, v.sha FROM versions v JOIN repos r ON "
                         "r.id=v.repo_id WHERE v.state='indexed' ORDER BY r.name, v.sha").fetchall()
        if repos:
            for want in repos:
                if not any(r[1].lower() == want.lower() for r in rows):
                    raise RepoError("no indexed version of %s" % want,
                                    "repos names repositories listed by versions()", "validation")
            low = {w.lower() for w in repos}
            rows = [r for r in rows if r[1].lower() in low]
        if versions:
            keep = []
            for want in versions:
                hit = [r for r in rows if len(want) >= 7 and r[2].startswith(want.lower())]
                if not hit:
                    raise RepoError("no indexed version has commit %r in the repos searched" % want,
                                    "versions holds commit ids (7 or more characters) listed by "
                                    "versions()", "validation")
                keep += hit
            rows = sorted(set(keep), key=lambda r: (r[1].lower(), r[2]))
        if not rows:
            raise RepoError("no version is indexed yet", "add_versions has indexed at least one "
                            "version; status() shows the queue", "unavailable")
        return rows

    def _one(self, c, repo: str, commit: str) -> tuple:
        if not c.execute("SELECT 1 FROM versions v JOIN repos r ON r.id=v.repo_id WHERE r.name=? "
                         "AND v.sha GLOB ?", (repo, commit.lower() + "*")).fetchone():
            self._refuse_unavailable(c, repo, commit)
        rows = self._select(c, [repo], [commit])
        if len(rows) != 1:
            raise RepoError("commit %s matches %d held versions of %s" % (commit, len(rows), repo),
                            "commit has enough characters to name one version")
        return rows[0]

    def _pending(self, c) -> list[dict]:
        return [{"repo": r, "ref": f, "state": s, **({"note": e} if e else {})}
                for r, f, s, e in c.execute(
            "SELECT repo, ref, state, error FROM requests WHERE state IN ('queued','running') ORDER BY id")]

    def _searched(self, c, rows: list[tuple], path_glob: Optional[str], full: bool,
                  only: Optional[tuple] = None) -> dict:
        """What was searched. `only`: the tool reads just these file types, so count just those."""
        ids = ",".join(str(r[0]) for r in rows)
        glob, args = (" AND f.path GLOB ?", [path_glob]) if path_glob else ("", [])
        # Counting millions of file rows takes seconds, so it is remembered until the index moves.
        # Any newly searchable contents add a unit, and any new version adds a version.
        key = (ids, path_glob, only, c.execute("SELECT (SELECT max(id) FROM units), "
                                         "(SELECT max(id) FROM versions)").fetchone())
        by = self._counts.get(key)
        tally = [self._tally.get(r[0]) for r in rows]
        ext = path_glob[1:] if path_glob and path_glob[1:] in TEXT_EXT and path_glob[0] == "*" else None
        if by is None and None not in tally and (ext or not path_glob):
            by = {}
            for t in tally:
                for (e, state), n in t.items():
                    if ext and not e.endswith(ext):
                        continue
                    if only and not e.rstrip("~").endswith(only):
                        state = "other_type"
                    if n:
                        by[state] = by.get(state, 0) + n
        if by is None:
            state = "b.state" if not only else "CASE WHEN %s THEN b.state ELSE 'other_type' END" % (
                " OR ".join("lower(f.path) GLOB '*%s'" % e for e in only))
            by = dict(c.execute("SELECT %s, count(*) FROM files f JOIN blobs b ON b.id=f.blob_id "
                                "WHERE f.version_id IN (%s)%s GROUP BY 1" % (state, ids, glob), args))
            if len(self._counts) > 200:
                self._counts.clear()
            self._counts[key] = by
        names = ["%s@%s" % (r[1], r[2]) for r in rows]
        out = {"repos": len({r[1] for r in rows}), "versions": len(rows),
               "files_searched": by.get("indexed", 0),
               "files_not_searched": {k: v for k, v in by.items() if k != "indexed"},
               "extensions": list(only or TEXT_EXT),
               "versions_digest": hashlib.sha256("\n".join(names).encode()).hexdigest()}
        if path_glob:
            out["path_glob"] = path_glob
        if full or len(rows) <= 10:
            out["version_list"] = names
        return out

    @staticmethod
    def _hits(c, rows: list[tuple], match: str, glob: str, args: list) -> None:
        """Fill the temporary table `hit`: one row per distinct file that matches, in scope."""
        c.execute("CREATE TEMP TABLE sel(id INTEGER PRIMARY KEY)")
        c.executemany("INSERT INTO sel VALUES(?)", ((r[0],) for r in rows))
        try:
            c.execute(
                "CREATE TEMP TABLE hit AS SELECT blob_id, unit, min(rank) AS rank FROM ("
                "SELECT u.blob_id, u.id AS unit, w.rank AS rank FROM words w JOIN units u ON "
                "u.id=w.rowid WHERE words MATCH ?) h WHERE EXISTS (SELECT 1 FROM files f JOIN "
                "sel ON sel.id=f.version_id WHERE f.blob_id=h.blob_id%s) GROUP BY blob_id"
                % glob, [match, *args])
        except sqlite3.OperationalError as exc:
            if "fts5" not in str(exc) and "no such column" not in str(exc):
                raise
            raise RepoError("the query is not valid: %s" % exc,
                            'words, "a phrase", NEAR(a b, 10), prefix*, and AND / OR / NOT '
                            "in capitals between terms")

    def search(self, query: str, repos=None, versions=None, path_glob=None, limit: int = 20,
               offset: int = 0) -> dict:
        if not 0 <= limit <= MAX_LIMIT or offset < 0:
            raise RepoError("limit %d, offset %d" % (limit, offset),
                            "limit is 0 to %d and offset is 0 or more" % MAX_LIMIT)
        match, words = fts_query(query)
        with closing(self._connect()) as c:
            c.execute("BEGIN")                       # one snapshot for counts, scope and results
            rows = self._select(c, repos, versions)
            glob, args = (" AND f.path GLOB ?", [path_glob]) if path_glob else ("", [])
            self._hits(c, rows, match, glob, args)
            total = c.execute("SELECT count(*) FROM hit").fetchone()[0]
            page = c.execute("SELECT h.blob_id, b.oid, b.bytes, u.first, u.last, b.lines FROM hit h "
                             "JOIN blobs b ON b.id=h.blob_id JOIN units u ON u.id=h.unit ORDER BY "
                             "h.rank, b.oid LIMIT ? OFFSET ?", (limit, offset)).fetchall()
            results = [self._result(c, *row, glob, args) for row in page]
            pending = self._pending(c)
            out = {"query": query, "total": total, "returned": len(results), "offset": offset,
                   "truncated": max(0, total - offset - len(results)), "results": results,
                   "complete": not pending,
                   "searched": self._searched(c, rows, path_glob, full=total == 0)}
            if pending:
                out["not_yet_indexed"] = {"count": len(pending), "first": pending[:10]}
        self._add_lines(results, words)
        return out

    def _scan(self, query: str, match: str, job: dict, repos, versions, path_glob, limit: int,
              offset: int, only: Optional[tuple] = None) -> dict:
        """Run `job` over every file matching `match`, in separate processes (see scan.py)."""
        if not 0 <= limit <= MAX_LIMIT or offset < 0:
            raise RepoError("limit %d, offset %d" % (limit, offset),
                            "limit is 0 to %d and offset is 0 or more" % MAX_LIMIT)
        glob = " AND (%s)" % " OR ".join("lower(f.path) GLOB '*%s'" % e for e in only or TEXT_EXT)
        args = []
        if path_glob:
            glob, args = glob + " AND f.path GLOB ?", [path_glob]
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            rows = self._select(c, repos, versions)
            self._hits(c, rows, match, glob, args)
            n = c.execute("SELECT count(*) FROM hit").fetchone()[0]
            if n > MAX_SCAN_FILES:
                raise TooManyFiles("%d files match the words, and each would have to be read" % n,
                                "at most %d files match: name fewer repos or versions, give a "
                                "path_glob, or add rarer words" % MAX_SCAN_FILES)
            # CROSS JOIN fixes the order: started from `files`, looking up one hit took seconds.
            files = c.execute(
                "SELECT b.oid, min(r.name || char(0) || f.path || char(0) || v.sha), r.name, v.sha, "
                "f.path, count(*), json_group_array(DISTINCT r.name) FROM hit h CROSS JOIN blobs b "
                "ON b.id=h.blob_id CROSS JOIN files f ON f.blob_id=h.blob_id JOIN sel ON sel.id=f.version_id "
                "JOIN versions v ON v.id=f.version_id JOIN repos r ON r.id=v.repo_id WHERE 1%s "
                "GROUP BY h.blob_id ORDER BY 2" % glob, args).fetchall()
            pending = self._pending(c)
            searched = self._searched(c, rows, path_glob, full=False, only=only)
        todo = [[k, f[0], f[4], [str(self.git.dir(r)) for r in json.loads(f[6]) if
                                 self.git.has_copy(r)]] for k, f in enumerate(files)]
        # Dealt out in turn, so that each process gets a similar mix.
        parts = [p for p in (todo[k::SCAN_PROCESSES] for k in range(SCAN_PROCESSES)) if p]
        got: dict = {}
        if parts:
            with ThreadPoolExecutor(len(parts)) as pool:
                for lines in pool.map(lambda p: self._scan_part({**job, "files": p}), parts):
                    for k, count, found in lines:
                        got[k] = (count, found)
        read = {k: g for k, g in got.items() if g[0] is not None}
        total = sum(g[0] for g in read.values())
        results, seen = [], 0
        for k in sorted(read):
            count, found = read[k]
            for i in range(max(0, offset - seen), min(count, offset + limit - seen)):
                if i < len(found):
                    f = files[k]
                    results.append({**self._place(f[2], f[3], f[4]), "blob": f[0],
                                    "places_total": f[5], **found[i]})
            seen += count
        if not total:
            searched["version_list"] = ["%s@%s" % (r[1], r[2]) for r in rows]
        no_copy = sum(g[0] is None for g in got.values())
        out = {"query": query, "total": total, "returned": len(results), "offset": offset,
               "truncated": max(0, total - offset - len(results)), "results": results,
               "files_with_words": len(files), "files_with_match": sum(g[0] > 0 for g in read.values()),
               "files_without_match": sum(g[0] == 0 for g in read.values()),
               "files_without_copy": no_copy, "files_not_reached": len(files) - len(got),
               "complete": not pending and len(read) == len(files), "searched": searched}
        if pending:
            out["not_yet_indexed"] = {"count": len(pending), "first": pending[:10]}
        return out

    def _scan_part(self, job: dict) -> list:
        script = Path(__file__).with_name("scan.py")
        p = subprocess.Popen([sys.executable, "-X", "utf8", str(script)], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.git._env())
        data = json.dumps({**job, "budget": SCAN_SECONDS}).encode()
        try:
            out, err = p.communicate(data, timeout=SCAN_SECONDS + 5)
        except subprocess.TimeoutExpired:            # stuck inside one file: keep the others
            p.kill()
            out, err = p.communicate()
        else:
            if p.returncode:
                raise RepoError("the scan failed: %s" % err.decode("utf-8", "replace")[-300:],
                                "the same request, retried", "unavailable")
        return [json.loads(l) for l in out.split(b"\n")[:-1]]

    @staticmethod
    def _check_pattern(pattern: str) -> None:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise RepoError("the pattern is not valid: %s" % exc, "a Python regular expression")

    def search_lines(self, query: str, pattern: str, ignore_case: bool = False, repos=None,
                     versions=None, path_glob=None, limit: int = 50, offset: int = 0) -> dict:
        self._check_pattern(pattern)
        out = self._scan(query, fts_query(query)[0], {"mode": "lines", "pattern": pattern,
                         "ignore_case": ignore_case}, repos, versions, path_glob, limit, offset)
        return {"pattern": pattern, **out}

    def find_declaration(self, name: Optional[str] = None, match: str = "exact",
                         words: Optional[str] = None, pattern: Optional[str] = None,
                         ignore_case: bool = False, repos=None, versions=None, path_glob=None,
                         limit: int = 20, offset: int = 0) -> dict:
        if match not in decls.MATCHES:
            raise RepoError("match %r" % match, "match is one of " + ", ".join(decls.MATCHES))
        if not name and not words:
            raise RepoError("neither name nor words was given", "name, words or both")
        if name and (not re.search(r"[^\W_]", name) or re.search(r'[\s"]', name)):
            raise RepoError("%r is not a name" % name, "name is one identifier, without spaces")
        if pattern:
            self._check_pattern(pattern)
        find = []
        if name:
            # The written name, or its camelCase parts: a suffix can start inside a longer word.
            star = "*" if match in ("prefix", "contains") else ""
            find.append('("%s"%s OR "%s"%s)' % (name, star, split_name(name) or name, star))
        if words:
            find.append("(%s)" % fts_query(words)[0])

        def scan(terms):
            return self._scan(" ".join(x for x in (name, words) if x), " AND ".join(terms),
                              {"mode": "decls", "name": name or "",
                               "match": match if name else "contains",
                               "pattern": pattern, "ignore_case": ignore_case},
                              repos, versions, path_glob, limit, offset, decls.EXTENSIONS)

        last = (name or "").rsplit(".", 1)[-1]
        if match == "exact" and name and re.search(r"[^\W_]", last) and last != name:
            # `A.b` may be written `b` inside `namespace A`, in another part of a large file.
            try:
                out = scan(['"%s"' % last] + find[1:])
            except TooManyFiles as exc:
                out = scan(find)
                out["complete"] = False
                out["note"] = ("%s; so only files that write %r in full were read. `%s` inside a "
                               "namespace is not covered: narrow by repos or words" % (exc, name, last))
        else:
            out = scan(find)
        return {"match": match, "pattern": pattern, "outer_context": "listed as written, not resolved",
                "languages": ["Lean", "Rocq", "Agda", "Metamath"], **out}

    def _result(self, c, bid, oid, size, first, last, nlines, glob, args) -> dict:
        places = c.execute(
            "SELECT r.name, v.sha, f.path FROM files f JOIN sel ON sel.id=f.version_id JOIN "
            "versions v ON v.id=f.version_id JOIN repos r ON r.id=v.repo_id WHERE f.blob_id=?%s "
            "ORDER BY r.name, f.path, v.sha" % glob, (bid, *args)).fetchall()
        out = {"blob": oid, "bytes": size, "places_total": len(places),
               "places": [self._place(*p) for p in places[:20]]}
        if (first, last) != (1, nlines):
            out["matched_part"] = [first, last]
        # Versions of the same repos that were searched and do NOT hold these exact contents.
        have = {(p[0], p[1]) for p in places}
        other = c.execute("SELECT r.name, v.sha FROM sel JOIN versions v ON v.id=sel.id JOIN repos "
                          "r ON r.id=v.repo_id WHERE r.name IN (%s) ORDER BY 1, 2"
                          % ",".join("?" * len({h[0] for h in have})),
                          sorted({h[0] for h in have})).fetchall()
        out["not_in_versions"] = ["%s@%s" % o for o in other if o not in have]
        out["_span"] = (first, last)
        return out

    @staticmethod
    def _place(repo, sha, path) -> dict:
        return {"repo": repo, "commit": sha, "path": path,
                "url": "https://github.com/%s/blob/%s/%s" % (repo, sha, quote(path))}

    def _add_lines(self, results: list[dict], words: list[str]) -> None:
        todo = {r["blob"]: r for r in results}
        for r in results:
            r["copy_held"] = False
        for repo in dict.fromkeys(p["repo"] for r in results for p in r["places"]):
            want = [o for o, r in todo.items() if any(p["repo"] == repo for p in r["places"])]
            for oid, data in self.git.read_blobs(repo, want):
                if data is not None:
                    r = todo.pop(oid)
                    a, b = r["_span"]
                    r["copy_held"] = True
                    r["lines"] = best_lines(data.decode("utf-8", "replace").split("\n")[a - 1:b],
                                            a, words)
        for r in results:
            del r["_span"]

    def locate(self, repo=None, commit=None, path=None, blob=None) -> dict:
        """Every held place of one file, from the index alone: works after the copy is gone."""
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            if blob:
                if repo or commit or path:
                    raise RepoError("blob was given with repo, commit or path",
                                    "either blob, or all of repo, commit and path")
                oid = blob.lower()
            elif repo and commit and path:
                v = self._one(c, repo, commit)
                row = c.execute("SELECT b.oid FROM files f JOIN blobs b ON b.id=f.blob_id WHERE "
                                "f.version_id=? AND f.path=?", (v[0], path)).fetchone()
                if not row:
                    raise RepoError("%s@%s has no file %s" % (v[1], v[2], path),
                                    "path is a file in that version (case-sensitive, '/' between "
                                    "folders)", "validation")
                oid = row[0]
            else:
                raise RepoError("not enough to identify a file",
                                "either blob, or all of repo, commit and path")
            row = c.execute("SELECT id, bytes, lines, state FROM blobs WHERE oid=?",
                            (oid,)).fetchone()
            if not row:
                raise RepoError("no indexed version holds blob %s" % oid,
                                "blob is a full 40-character git blob id held by some version",
                                "validation")
            places = c.execute("SELECT r.name, v.sha, f.path FROM files f JOIN versions v ON "
                               "v.id=f.version_id JOIN repos r ON r.id=v.repo_id WHERE f.blob_id=? "
                               "ORDER BY r.name, v.sha, f.path", (row[0],)).fetchall()
        held = any(not self.git.missing(r, [oid]) for r in dict.fromkeys(p[0] for p in places))
        return {"blob": oid, "bytes": row[1], "lines": row[2], "index_state": row[3],
                "copy_held": held, "places_total": len(places),
                "places": [self._place(*p) for p in places[:200]]}

    def read_file(self, repo: str, commit: str, path: str, start_line: int = 1,
                  end_line: Optional[int] = None, allow_fetch: bool = False) -> dict:
        loc = self.locate(repo=repo, commit=commit, path=path)
        oid = loc["blob"]
        with closing(self._connect()) as c:
            _, name, sha = self._one(c, repo, commit)
        source, data = "local copy", dict(self.git.read_blobs(name, [oid]))[oid]
        if data is None:
            if not allow_fetch:
                raise RepoError("no local copy of %s@%s:%s (blob %s)" % (name, sha, path, oid),
                                "allow_fetch=true, which downloads this one file from GitHub",
                                "unavailable")
            self.git.fetch_blobs(name, [oid])
            source, data = "fetched from GitHub", dict(self.git.read_blobs(name, [oid]))[oid]
        # git already checks this on read; asserted here because it is the promise being made.
        if hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest() != oid:
            raise RepoError("the bytes read for %s do not match its blob id" % oid,
                            "the local copy is deleted and fetched again", "integrity")
        if b"\0" in data[:8192]:
            raise RepoError("%s is a binary file" % path, "path is a text file; locate() gives its "
                            "url", "validation")
        lines = data.decode("utf-8", "replace").split("\n")
        end = min(end_line or len(lines), len(lines))
        if not 1 <= start_line <= end:
            raise RepoError("lines %s to %s of a %d-line file" % (start_line, end_line, len(lines)),
                            "1 <= start_line <= end_line, inside the file")
        last = min(end, start_line + MAX_READ_LINES - 1)
        body = "\n".join(lines[start_line - 1:last])
        cut = len(body) > MAX_READ_CHARS
        return {**self._place(name, sha, path), "blob": oid, "source": source,
                "total_lines": len(lines), "start_line": start_line, "end_line": last,
                "truncated": cut or last < end, "text": body[:MAX_READ_CHARS]}

    def versions(self, repo: Optional[str] = None) -> dict:
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            rows = c.execute(
                "SELECT r.name, v.sha, v.committed_at, v.indexed_at, v.files, v.text_files, "
                "(SELECT json_group_array(label) FROM labels WHERE version_id=v.id) FROM versions v "
                "JOIN repos r ON r.id=v.repo_id WHERE ? IS NULL OR r.name=? ORDER BY r.name, "
                "v.committed_at", (repo, repo)).fetchall()
            gone = self._unavailable(c, repo)
        if repo and not rows and not gone:
            raise RepoError("no indexed version of %s" % repo, "repo is one that add_versions has "
                            "indexed; versions() without repo lists them", "validation")
        held = {n: self.git.has_copy(n) for n in {r[0] for r in rows}}
        return {"total": len(rows), "versions": [
            {"repo": n, "commit": s, "committed_at": d, "indexed_at": i, "files": f,
             "text_files": t, "labels": json.loads(l), "copy_held": held[n]}
            for n, s, d, i, f, t, l in rows], "unavailable": gone}

    def compare(self, repo: str, a: str, b: str, path_glob: Optional[str] = None,
                limit: int = 200) -> dict:
        if not 0 <= limit <= 1000:
            raise RepoError("limit %d" % limit, "limit is 0 to 1000")
        glob = path_glob or "*"
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            va, vb = self._one(c, repo, a), self._one(c, repo, b)
            q = ("SELECT f.path, b.oid FROM files f JOIN blobs b ON b.id=f.blob_id WHERE "
                 "f.version_id=? AND f.path GLOB ?")
            fa, fb = dict(c.execute(q, (va[0], glob))), dict(c.execute(q, (vb[0], glob)))
        rows = [{"path": p, "change": "added" if p not in fa else "removed" if p not in fb
                 else "changed", "a_blob": fa.get(p), "b_blob": fb.get(p)}
                for p in sorted(fa.keys() | fb.keys()) if fa.get(p) != fb.get(p)]
        return {"repo": va[1], "a": va[2], "b": vb[2], "files_a": len(fa), "files_b": len(fb),
                "same": sum(fa[p] == fb.get(p) for p in fa), "different": len(rows),
                "truncated": max(0, len(rows) - limit), "files": rows[:limit]}

    def status(self) -> dict:
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            n = lambda q: c.execute(q).fetchone()[0]            # noqa: E731
            out = {"repos": n("SELECT count(DISTINCT repo_id) FROM versions"),
                   "versions": n("SELECT count(*) FROM versions"),
                   "distinct_files": dict(c.execute("SELECT state, count(*) FROM blobs GROUP BY 1")),
                   "text_bytes_indexed": n("SELECT coalesce(sum(bytes),0) FROM blobs WHERE "
                                           "state='indexed'"),
                   "requests": dict(c.execute("SELECT state, count(*) FROM requests GROUP BY 1")),
                   "pending": self._pending(c)[:50],
                   "failed": [dict(zip(("request", "repo", "ref", "error_type", "error"), r))
                              for r in c.execute(
                                  "SELECT id, repo, ref, error_type, error FROM requests q WHERE "
                                  "state='failed' AND NOT EXISTS (SELECT 1 FROM requests d WHERE "
                                  "d.repo=q.repo AND d.ref=q.ref AND d.id>q.id) ORDER BY id")]}
        return {**out, "index_path": str(self.db_path),
                "index_bytes": self.db_path.stat().st_size, "copies_path": str(self.git.copies),
                "copies_bytes": sum(self.git.sizes().values()),
                "copies_max_bytes": self.max_copies,
                "disk_free_bytes": shutil.disk_usage(self.db_path.parent).free,
                "extensions": list(TEXT_EXT), "max_file_bytes": MAX_BYTES}
