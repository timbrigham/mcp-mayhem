"""The paper index: PDFs and text files in local folders, searchable by page.

Kept apart from the repository index on purpose: one server, two indexes. A
repository file is identified by repo + commit + path and can be fetched again; a paper is
identified by the SHA-256 of its bytes and the file on disk is the only copy. So: its own
database, its own background thread, its own statement of what was searched.

What is stored is text EXTRACTED from a page. It finds pages; it is not evidence of what one says.
This module never writes to the folders.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import threading
import time
import unicodedata
from bisect import bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from typing import Optional

from repos_core import ocr
from repos_core.gitstore import RepoError
from repos_core.index import MAX_LIMIT, SPLIT_LINES, _now, fold, fts_query, names_of

SCHEMA_VERSION = 1
EXTRACT_VERSION = 2                     # raise it when extraction changes: everything is redone
TEXT_EXT = (".txt", ".html", ".htm", ".md", ".lean", ".v", ".agda", ".lagda", ".tex")
EXTENSIONS = (".pdf", *TEXT_EXT)
RESCAN_SECONDS = 60
PDF_SECONDS = 300
WORKERS = max(1, min(4, (os.cpu_count() or 2) // 2))
FRESH_SECONDS = 8                       # a search may spend this long on files that just arrived
LITTLE_TEXT = 100
MAX_READ_PAGES = 10
MAX_LISTED = 400

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS docs(
    id INTEGER PRIMARY KEY, sha TEXT NOT NULL UNIQUE, kind TEXT NOT NULL, bytes INTEGER NOT NULL,
    units INTEGER NOT NULL, error TEXT, extractor TEXT, indexed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files(
    root TEXT NOT NULL, path TEXT NOT NULL, doc_id INTEGER, size INTEGER, mtime INTEGER,
    error TEXT, PRIMARY KEY(root, path)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS files_doc ON files(doc_id);
CREATE TABLE IF NOT EXISTS units(
    id INTEGER PRIMARY KEY, doc_id INTEGER NOT NULL, n INTEGER NOT NULL, printed TEXT, flag TEXT);
CREATE INDEX IF NOT EXISTS units_doc ON units(doc_id, n);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(
    text, alt, tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS whole USING fts5(
    text, alt, tokenize='unicode61 remove_diacritics 2');
"""

# Letters that are one character in a PDF font and several, or a plain one, in a query: the
# ligatures and the mathematical alphabets. NOT all of NFKC, which would turn x² into x2.
_ODD_LETTER = re.compile("[\ufb00-\ufb06\U0001d400-\U0001d7ff]")
_BREAK = re.compile(r"([^\W\d_])[-\u2010\u00ad][ \t]*\n[ \t]*(?=[^\W\d_])")
_LONG_WORD = re.compile(r"[^\W\d_]{3,}")
_PHOTO = re.compile(r"^\[photo: (.+)\]$", re.M)
PHOTO_CAUTION = ("read from a photo by a model, never to be quoted: words, formulas and page numbers "
                 "can be wrong or missing where the text looks right, and lines of the facing page "
                 "can be mixed in, so check the photo")
SCAN_CAUTION = ("read from the page image by a model, never to be quoted: words and formulas can be "
                "wrong or missing where the text looks right, so check the page")
_EDGE_NUMBER = re.compile(r"(?<![\w.])\d{1,4}(?![\w.])")


def clean(text: str) -> str:
    text = _ODD_LETTER.sub(lambda m: unicodedata.normalize("NFKC", m.group()), text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def join_lines(text: str) -> str:
    """Words split over a line end put back together. Only before a small letter: `Zermelo-` /
    `Fraenkel` keeps its hyphen. `well-` / `known` becomes `wellknown`, so the text as printed
    is indexed too, in the second column."""
    out = _BREAK.sub(lambda m: m.group(1) if text[m.end():m.end() + 1].islower() else m.group(),
                     text)
    return out.replace("\u00ad", "")


def page_flag(text: str) -> Optional[str]:
    """Why a miss on this page means little. `little_text`: a scan, or a nearly blank page.
    `garbled`: few whole words came out, because the font gives no usable letters or because the
    page is nearly all formulas. Odd characters alone are NOT the test: measured 2026-12-25, it
    marked 370 of 20,727 pages, most of them ordinary prose around large brackets."""
    solid = "".join(text.split())
    if len(solid) < LITTLE_TEXT:
        return "little_text"
    wordy = sum(map(len, _LONG_WORD.findall(text)))
    return "garbled" if wordy < .25 * len(solid) else None


def printed_numbers(pages: list[str]) -> list[Optional[str]]:
    """The page number printed on each page, or None. A number counts only when it stands in the
    first or last two lines AND at least two of the four neighbouring pages carry the number that
    fits it, so a year or a section number in a header is not taken for one. It must also agree
    with most of the numbers accepted within three pages: a `1` from a formula can fit by chance."""
    seen = []
    for p in pages:
        lines = [l for l in p.split("\n") if l.strip()]
        seen.append({int(n) for l in lines[:2] + lines[-2:] for n in _EDGE_NUMBER.findall(l)})
    out: list[Optional[int]] = []
    for i, nums in enumerate(seen):
        fit = [n for n in nums if sum(0 <= i + d < len(seen) and n + d in seen[i + d]
                                      for d in (-2, -1, 1, 2)) >= 2]
        out.append(fit[0] if len(fit) == 1 else None)

    def agrees(i: int) -> bool:
        near = [out[k] - k == out[i] - i for k in range(max(0, i - 3), min(len(out), i + 4))
                if k != i and out[k] is not None]
        return 2 * sum(near) > len(near)
    return [str(n) if n is not None and agrees(i) else None for i, n in enumerate(out)]


class _Html(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "table",
             "section", "article", "td", "dt", "dd"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip += 1
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def html_text(s: str) -> str:
    p = _Html()
    p.feed(s)
    p.close()
    return "".join(p.out)


def spans(ns: list[int]) -> str:
    """[1, 2, 3, 7] -> '1-3, 7'"""
    out: list[list[int]] = []
    for n in ns:
        if out and n == out[-1][1] + 1:
            out[-1][1] = n
        else:
            out.append([n, n])
    return ", ".join(str(a) if a == b else "%d-%d" % (a, b) for a, b in out)


def excerpt(text: str, query: str, words: list[str], width: int = 320) -> str:
    """The stretch of the page that shows the match, on one line."""
    flat = " ".join(text.split())
    folded, at = [], []
    for i, ch in enumerate(flat):
        f = ch.lower() if ch.isascii() else fold(ch)
        folded.append(f)
        at += [i] * len(f)
    f = "".join(folded)
    start = None
    for phrase in re.findall(r'"([^"]+)"', query):
        ws = [re.escape(fold(w)) for w in re.findall(r"[^\W_]+", phrase)]
        m = ws and re.search(r"(?<![^\W_])" + r"[\W_]+".join(ws), f)
        if m:
            start = m.start()
            break
    if start is None:
        hits = sorted((m.start(), w) for w in set(words)
                      for m in re.finditer(r"(?<![^\W_])" + re.escape(w), f))
        if not hits:
            return flat[:width]
        starts = [h[0] for h in hits]
        start = max(hits, key=lambda h: (len({w for _, w in hits[bisect_right(starts, h[0] - 1):
                                         bisect_right(starts, h[0] + width // 2)]}), -h[0]))[0]
    a = max(0, at[start] - width // 4)
    b = min(len(flat), a + width)
    return ("…" if a else "") + flat[a:b] + ("…" if b < len(flat) else "")


def load_config(path: Path) -> tuple[list[tuple[str, Path]], Optional[str]]:
    """([(name, folder)], pdftotext or None). A missing file means no folder is set up."""
    if not path.exists():
        return [], None
    try:
        cfg = json.loads(path.read_text(encoding="utf-8-sig"))
        roots = [(r["name"], Path(r["path"])) for r in cfg["roots"]]
        ok = roots and len({n for n, _ in roots}) == len(roots)
        ok = ok and all(isinstance(n, str) and n and p.is_absolute() for n, p in roots)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RepoError("%s could not be used: %s: %s" % (path, type(exc).__name__, exc),
                        "it holds roots: [{name, path}] as in papers.sample.json", "config")
    if not ok:
        raise RepoError("%s needs at least one root, with distinct names and absolute paths" % path,
                        "roots is a list of {name, path}", "config")
    return roots, cfg.get("pdftotext")


class Papers:
    def __init__(self, db_path: Path, config_path: Path):
        self.db_path, self.config_path = Path(db_path), Path(config_path)
        self.roots, exe = load_config(self.config_path)
        self.pdftotext = exe or shutil.which("pdftotext")
        self.wake = threading.Event()
        self._lock = threading.Lock()
        self._pending: Optional[int] = None         # None until the first pass has counted them
        self._root_error: dict[str, str] = {}
        self._other: dict[str, dict[str, int]] = {}
        self._checked: Optional[str] = None
        self.work = self.db_path.parent / "papers-work"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(self.work, ignore_errors=True)
        with closing(self._connect()) as c, c:
            c.executescript(_SCHEMA)
            c.execute("INSERT OR IGNORE INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
            have = c.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0]
            if have != str(SCHEMA_VERSION):
                raise RepoError("paper index %s has schema %s, this server needs %d"
                                % (self.db_path, have, SCHEMA_VERSION),
                                "that file is removed, so the papers are read again", "config")
            if "by_model" not in {r[1] for r in c.execute("PRAGMA table_info(units)")}:
                c.execute("ALTER TABLE units ADD COLUMN by_model INTEGER NOT NULL DEFAULT 0")
            # A folder taken out of the configuration is no longer searched. One that is merely
            # missing today keeps its rows: see _walk.
            for (r,) in c.execute("SELECT DISTINCT root FROM files").fetchall():
                if r not in {n for n, _ in self.roots}:
                    self._recheck_copies(c, r, [p for (p,) in c.execute(
                        "SELECT path FROM files WHERE root=?", (r,))])
                    c.execute("DELETE FROM files WHERE root=?", (r,))
            # Read again: anything that failed, and anything an older version extracted.
            c.execute("UPDATE files SET size=NULL WHERE doc_id IS NULL OR doc_id IN (SELECT id "
                      "FROM docs WHERE error IS NOT NULL OR extractor NOT LIKE ?)",
                      ("v%d %%" % EXTRACT_VERSION,))
            self._drop_orphans(c)

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.db_path, timeout=60)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA synchronous=NORMAL")
        c.execute("PRAGMA temp_store=MEMORY")
        c.create_function("scan_of", 1, lambda e: (e or "").partition(" | scan ")[2])
        return c

    # ---------------------------------------------------------------- reading the folders

    def _walk(self, root: Path) -> tuple[dict[str, tuple[int, int]], dict[str, int]]:
        """Raises OSError when any part cannot be listed: files missing from a partial listing
        must not be taken for deleted ones."""
        found, other = {}, {}

        def stop(exc):
            raise exc
        for d, dirs, names in os.walk(root, onerror=stop):
            dirs[:] = [x for x in dirs if x != ".git"]
            beside = {n[:-4] + ocr.PDF_SUFFIX for n in names if n.lower().endswith(".pdf")}
            for n in names:
                p = os.path.join(d, n)
                if n in beside and self._is_scan_text(p):   # part of its PDF, not its own paper
                    continue
                ext = os.path.splitext(n)[1].lower()
                if ext not in EXTENSIONS:
                    other[ext or "(none)"] = other.get(ext or "(none)", 0) + 1
                    continue
                try:
                    key = self._stamp(p)
                except FileNotFoundError:           # gone since the listing
                    continue
                found[os.path.relpath(p, root).replace(os.sep, "/")] = key
        return found, other

    @staticmethod
    def _scan_text(pdf) -> Path:
        return Path(os.path.splitext(pdf)[0] + ocr.PDF_SUFFIX)

    @staticmethod
    def _is_scan_text(path) -> bool:
        """Whether the OCR command wrote it. Anyone's own `x.ocr.md` is a text file like another."""
        try:
            with open(path, "rb") as f:
                return f.read(64).removeprefix(b"\xef\xbb\xbf").startswith(ocr.PDF_MARK.encode())
        except OSError:                             # in use: the OCR command is saving it
            return True

    def _stamp(self, path) -> tuple[int, int]:
        """(size, time) of a file; for a PDF, plus those of the scan text beside it, so that a
        change in either is noticed."""
        s = os.stat(path)
        if str(path).lower().endswith(".pdf"):
            try:
                t = os.stat(self._scan_text(path))
                return s.st_size + t.st_size, s.st_mtime_ns + t.st_mtime_ns
            except FileNotFoundError:
                pass
        return s.st_size, s.st_mtime_ns

    def _scan_pages(self, pdf: Path, sha: str) -> tuple[dict[int, str], str]:
        """({page: text read by a model}, digest of that and of how it is used), or ({}, "") without any.
        Raises OSError when the file is there and cannot be opened now."""
        try:
            texts = ocr.pdf_texts(self._scan_text(pdf).read_text(encoding="utf-8-sig"), sha)
            ordered = sorted(texts.items())
        except (FileNotFoundError, ValueError, KeyError, TypeError):    # none, or damaged
            return {}, ""
        return texts, hashlib.sha256(json.dumps([2, ordered]).encode()
                                     ).hexdigest()[:16] if texts else ""

    def _copies_scan(self, c, sha: str, root: str, path: str) -> list[tuple[dict[int, str],
                                                                               Optional[str]]]:
        """_scan_pages of the other places in the library that hold this same PDF. The digest is
        None for one that cannot be looked at now: in use, or in a folder that is not there."""
        folders, out = dict(self.roots), []
        for r, p in c.execute(
                "SELECT f.root, f.path FROM files f JOIN docs d ON d.id=f.doc_id WHERE d.sha=? AND "
                "NOT (f.root=? AND f.path=?) ORDER BY 1, 2", (sha, root, path)).fetchall():
            if r not in folders:
                continue
            try:
                out.append(({}, None) if r in self._root_error else
                           self._scan_pages(folders[r] / p, sha))
            except OSError:
                out.append(({}, None))
        return out

    def _pdf_pages(self, data: bytes, sha: str) -> list[str]:
        if not self.pdftotext:
            raise RepoError("pdftotext was not found", "Poppler is installed, or papers.json "
                            "names its pdftotext", "config")
        # A copy under a plain name: the bytes read are the bytes hashed, and a file name outside
        # the Windows code page cannot break the call. NOT in the temp folder, which a Microsoft
        # Store Python has redirected to a place this child process does not see.
        self.work.mkdir(exist_ok=True)
        # Named for the thread too: the same bytes can sit in the library twice.
        tmp = self.work / ("%s-%d.pdf" % (sha[:16], threading.get_ident()))
        tmp.write_bytes(data)
        try:
            r = subprocess.run([self.pdftotext, "-enc", "UTF-8", "-eol", "unix", str(tmp), "-"],
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=PDF_SECONDS,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise RepoError("no text after %d s" % PDF_SECONDS, "a PDF that can be read sooner")
        except OSError as exc:
            raise RepoError("pdftotext did not run: %s" % exc, "papers.json names a working "
                            "pdftotext", "config")
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:                         # held by a virus scan: cleared at next start
                pass
        pages = r.stdout.decode("utf-8", "replace").split("\f")[:-1]
        if r.returncode or not pages:
            raise RepoError("pdftotext gave no pages (exit %d): %s" % (
                r.returncode, r.stderr.decode("utf-8", "replace").strip()[:200]), "a readable PDF")
        return pages

    def _extract(self, root: str, path: str, full: Path) -> dict:
        try:
            size, mtime = self._stamp(full)
            data = full.read_bytes()
        except OSError as exc:
            return {"root": root, "path": path, "sha": None, "error": str(exc)[:200]}
        sha = hashlib.sha256(data).hexdigest()
        out = {"root": root, "path": path, "sha": sha, "bytes": len(data), "error": None,
               "size": size, "mtime": mtime,
               "kind": "pdf" if path.lower().endswith(".pdf") else "text"}
        busy = False
        try:
            texts, out["scan"] = self._scan_pages(full, sha) if out["kind"] == "pdf" else ({}, "")
        except OSError:                             # held by an editor or a virus scan
            texts, out["scan"], out["size"], busy = {}, "", None, True      # None: try again
        with closing(self._connect()) as c:
            row = c.execute("SELECT id, scan_of(extractor) FROM docs WHERE sha=? AND error IS NULL AND "
                            "extractor LIKE ?", (sha, "v%d %%" % EXTRACT_VERSION)).fetchone()
            if row and busy:
                return out                          # what is indexed stays until then
            if out["kind"] == "pdf":                # copies of one PDF share one entry
                copies = self._copies_scan(c, sha, root, path)
                if row and row[1] and out["scan"] != row[1]:
                    held = {digest for _, digest in copies}
                    if row[1] in held or None in held:
                        if row[1] not in held:
                            out["size"] = None      # it may come from that one: look again later
                        return out                  # what is indexed is still in the library
                for other, digest in copies:
                    if digest and not texts:
                        texts, out["scan"] = other, digest
            if row and row[1] == out["scan"]:
                return out                          # these bytes are already indexed
        try:
            if out["kind"] == "pdf":
                pages = self._pdf_pages(data, sha)
            else:
                text = data.decode("utf-8-sig", "replace")
                if path.lower().endswith((".html", ".htm")):
                    text = html_text(text)
                if text.startswith(ocr.MARK):
                    got = ocr.pages_of(text)
                    out.update(kind="photos", pages=[clean(t) for _, t, _ in got],
                               labels=[k for k, _, _ in got],
                               flags=[None if ok else "not_read" for _, _, ok in got])
                    return out
                lines = text.replace("\r\n", "\n").split("\n")
                pages = ["\n".join(lines[k:k + SPLIT_LINES])
                         for k in range(0, len(lines), SPLIT_LINES)]
            out["pages"] = [clean(p) for p in pages]
            if out["kind"] == "pdf":
                out["by_model"] = {n for n, p in enumerate(out["pages"], 1)
                                   if n in texts and page_flag(p)}
                for n in out["by_model"]:
                    out["pages"][n - 1] = clean(texts[n])
            elif text.startswith(ocr.PDF_MARK):     # scan text whose PDF is gone
                out["by_model"] = set(range(1, len(pages) + 1))
        except RepoError as exc:
            out["error"], out["pages"] = str(exc), []
        return out

    def _store(self, c, d: dict) -> None:
        if d["sha"] is None:
            c.execute("INSERT OR REPLACE INTO files VALUES(?,?,NULL,NULL,NULL,?)",
                      (d["root"], d["path"], d["error"]))
            return
        row = c.execute("SELECT id, scan_of(extractor), error IS NULL AND extractor LIKE ? FROM docs "
                        "WHERE sha=?", ("v%d %%" % EXTRACT_VERSION, d["sha"])).fetchone()
        # Two copies of one PDF can be read at the same time, before either is stored. The second
        # must not replace scan text that the first brought in: nothing would ever notice.
        held = {digest for _, digest in self._copies_scan(c, d["sha"], d["root"], d["path"])} \
            if "pages" in d and row and row[1] and row[2] else set()
        kept = held and (row[1] in held or None in held)
        if kept and row[1] not in held:
            d["size"] = None
        if "pages" in d and not kept:
            if row:
                self._drop_doc(c, row[0])
            pdf = d["kind"] == "pdf"
            doc = c.execute("INSERT INTO docs(id, sha, kind, bytes, units, error, extractor, "
                            "indexed_at) VALUES(?,?,?,?,?,?,?,?)", (
                                row and row[0], d["sha"], d["kind"], d["bytes"], len(d["pages"]),
                                d["error"], "v%d %s%s" % (
                                    EXTRACT_VERSION, self.pdftotext if pdf else "text",
                                    " | scan " + d["scan"] if d.get("scan") else ""),
                                _now())).lastrowid
            # A model leaves the page header out, so a number at the edge of its text is something
            # else. Measured 2026-12-25: page 624 of a journal was given as 2.
            model = d.get("by_model", ())
            nums = (printed_numbers(["" if n in model else p for n, p in enumerate(d["pages"], 1)])
                    if pdf else
                    d.get("labels") or [None] * len(d["pages"]))
            texts, alts = [], [Path(d["path"]).stem]
            for n, (raw, num) in enumerate(zip(d["pages"], nums), 1):
                text = join_lines(raw)
                alt = " zqzq ".join(x for x in (raw if text != raw else "", names_of(text)) if x)
                uid = c.execute("INSERT INTO units(doc_id, n, printed, flag, by_model) "
                                "VALUES(?,?,?,?,?)",
                                (doc, n, num, None if n in model else page_flag(raw) if pdf else
                                 d["flags"][n - 1] if "flags" in d else None, n in model)).lastrowid
                c.execute("INSERT INTO words(rowid, text, alt) VALUES(?,?,?)", (uid, text, alt))
                texts.append(text)
                alts.append(alt)
            c.execute("INSERT INTO whole(rowid, text, alt) VALUES(?,?,?)",
                      (doc, "\n".join(texts), " zqzq ".join(filter(None, alts))))
        else:
            if not row:                             # dropped between the check and now: next pass
                return
            doc = row[0]
        c.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,NULL)",
                  (d["root"], d["path"], doc, d["size"], d["mtime"]))

    @staticmethod
    def _drop_doc(c, doc: int) -> None:
        c.execute("DELETE FROM words WHERE rowid IN (SELECT id FROM units WHERE doc_id=?)", (doc,))
        c.execute("DELETE FROM units WHERE doc_id=?", (doc,))
        c.execute("DELETE FROM whole WHERE rowid=?", (doc,))
        c.execute("DELETE FROM docs WHERE id=?", (doc,))

    @staticmethod
    def _recheck_copies(c, root: str, gone: list[str]) -> None:
        """The scan text of a PDF can have come from a copy that is gone: read the others again."""
        c.executemany("UPDATE files SET size=NULL WHERE doc_id=(SELECT f.doc_id FROM files f JOIN "
                      "docs d ON d.id=f.doc_id WHERE f.root=? AND f.path=? AND "
                      "scan_of(d.extractor)<>'')", ((root, p) for p in gone))

    def _drop_orphans(self, c) -> None:
        for (doc,) in c.execute("SELECT id FROM docs WHERE id NOT IN (SELECT doc_id FROM files "
                                "WHERE doc_id IS NOT NULL)").fetchall():
            self._drop_doc(c, doc)

    def scan(self, seconds: Optional[float] = None) -> bool:
        """Bring the index in line with the folders. False if it could not finish: another pass
        is running, or `seconds` ran out (the background pass does the rest)."""
        end = None if seconds is None else time.monotonic() + seconds
        if not self._lock.acquire(timeout=-1 if seconds is None else .2):
            return False
        try:
            todo, listed = [], []
            with closing(self._connect()) as c:
                for name, folder in self.roots:
                    try:
                        found, self._other[name] = self._walk(folder)
                        self._root_error.pop(name, None)
                    except OSError as exc:
                        self._root_error[name] = "could not be listed: %s" % exc
                        continue
                    listed.append((name, folder, found))
                    gone = [p for (p,) in c.execute("SELECT path FROM files WHERE root=?", (name,))
                            if p not in found]
                    if gone:
                        with c:
                            self._recheck_copies(c, name, gone)
                            c.executemany("DELETE FROM files WHERE root=? AND path=?",
                                          ((name, p) for p in gone))
                            self._drop_orphans(c)
                for name, folder, found in listed:
                    have = {p: (s, m) for p, s, m in c.execute(
                        "SELECT path, size, mtime FROM files WHERE root=?", (name,))}
                    todo += [(name, p, folder / p) for p, k in found.items() if have.get(p) != k]
                self._pending = len(todo)
                with ThreadPoolExecutor(WORKERS) as pool:
                    for k in range(0, len(todo), WORKERS):
                        if end is not None and time.monotonic() > end:
                            self.wake.set()
                            return False
                        for d in pool.map(lambda t: self._extract(*t), todo[k:k + WORKERS]):
                            with c:
                                self._store(c, d)
                            self._pending -= 1
                if todo:
                    with c:
                        self._drop_orphans(c)       # the old contents of a changed file
            self._checked = _now()
            return True
        finally:
            self._lock.release()

    def run_background(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.wake.clear()
            try:
                self.scan()
            except Exception:                       # noqa: BLE001 - e.g. database busy: retry
                pass
            self.wake.wait(RESCAN_SECONDS)

    # ---------------------------------------------------------------- answering

    def _ready(self) -> None:
        if not self.roots:
            raise RepoError("no paper folder is set up", "%s names at least one folder (see "
                            "papers.sample.json) and the server is restarted" % self.config_path,
                            "config")
        self.scan(FRESH_SECONDS)

    def _scope(self, c, path_glob: Optional[str]) -> None:
        """Fill the temporary table `sel` with the distinct documents in scope."""
        c.execute("CREATE TEMP TABLE sel(id INTEGER PRIMARY KEY)")
        c.execute("INSERT INTO sel SELECT DISTINCT doc_id FROM files WHERE doc_id IS NOT NULL AND "
                  "(? IS NULL OR path GLOB ?)", (path_glob, path_glob))
        if not c.execute("SELECT 1 FROM files WHERE ? IS NULL OR path GLOB ? LIMIT 1",
                         (path_glob, path_glob)).fetchone():
            raise RepoError("no paper %s" % ("matches path_glob %r" % path_glob if path_glob else
                                             "is indexed yet"),
                            "path_glob matches a path listed by papers(); it is case-sensitive"
                            if path_glob else "the first pass over the folders has read a file; "
                            "status() shows how many are left",
                            "validation" if path_glob else "unavailable")

    def _state(self) -> dict:
        """Anything that makes the index less than the folders."""
        out = {}
        if self._pending is None or self._pending:
            out["files_not_yet_read"] = self._pending if self._pending is not None else "unknown"
        if self._root_error:
            out["folders_not_listed"] = dict(self._root_error)
        return out

    def _searched(self, c, path_glob: Optional[str], full: bool) -> dict:
        docs, files = c.execute("SELECT (SELECT count(*) FROM sel), (SELECT count(*) FROM files f "
                                "JOIN sel ON sel.id=f.doc_id)").fetchone()
        photos, unread = c.execute(
            "SELECT count(*), count(u.flag) FROM units u JOIN sel ON sel.id=u.doc_id JOIN docs d "
            "ON d.id=u.doc_id WHERE d.kind='photos'").fetchone()
        flags = dict(c.execute("SELECT coalesce(u.flag, ''), count(*) FROM units u JOIN sel ON "
                               "sel.id=u.doc_id JOIN docs d ON d.id=u.doc_id WHERE d.kind='pdf' "
                               "GROUP BY 1"))
        by_model = c.execute("SELECT count(*) FROM units u JOIN sel ON sel.id=u.doc_id JOIN "
                             "docs d ON d.id=u.doc_id WHERE u.by_model AND d.kind='pdf'").fetchone()[0]
        shas = [s for (s,) in c.execute("SELECT sha || scan_of(extractor) FROM docs JOIN sel USING(id) "
                                        "ORDER BY sha")]
        other: dict[str, int] = {}
        for by in self._other.values():
            for e, n in by.items():
                other[e] = other.get(e, 0) + n
        failed = self._failed(c, path_glob)
        out = {"folders": [n for n, _ in self.roots], "papers": docs - len(
                   {f["sha256"] for f in failed if f["sha256"]}), "files": files,
               "pdf_pages": sum(flags.values()), "photographed_pages": photos,
               "photographed_pages_not_read": unread,
               "pdf_pages_unreadable": {k: v for k, v in flags.items() if k},
               "pdf_pages_read_by_model": by_model,
               "papers_not_read": failed, "file_types_not_searched": other,
               "extensions": list(EXTENSIONS), "checked_at": self._checked,
               "papers_digest": hashlib.sha256("\n".join(shas).encode()).hexdigest()}
        if path_glob:
            out["path_glob"] = path_glob
        if full:
            bad = self._unreadable(c)
            # The whole list was 96 papers on every empty answer (2026-12-25), so: the papers a
            # miss says nothing about, the count of the rest, and where the full list is.
            out["mostly_unreadable"] = [{k: v for k, v in r.items() if k != "share"}
                                        for r in bad if r["share"] > .5]
            out["papers_with_some_unreadable_pages"] = len(bad) - len(out["mostly_unreadable"])
            out["full_list"] = "papers(unreadable_only=true)"
        return out

    @staticmethod
    def _failed(c, path_glob: Optional[str]) -> list[dict]:
        return [{"paper": p, "sha256": s, "reason": e} for p, s, e in c.execute(
            "SELECT f.path, d.sha, coalesce(f.error, d.error) FROM files f LEFT JOIN docs d ON "
            "d.id=f.doc_id WHERE (f.doc_id IS NULL OR d.error IS NOT NULL) AND (? IS NULL OR "
            "f.path GLOB ?) ORDER BY 1", (path_glob, path_glob))]

    @staticmethod
    def _unreadable(c) -> list[dict]:
        by: dict = {}
        for doc, n, units, flag in c.execute(
                "SELECT u.doc_id, u.n, d.units, u.flag FROM units u JOIN sel ON sel.id=u.doc_id "
                "JOIN docs d ON d.id=u.doc_id WHERE u.flag IS NOT NULL ORDER BY u.doc_id, u.n"):
            by.setdefault(doc, (units, {}))[1].setdefault(flag, []).append(n)
        out = [{"paper": c.execute("SELECT min(path) FROM files WHERE doc_id=?", (d,)).fetchone()[0],
                "pages": units, **{k: spans(v) for k, v in f.items()},
                "share": sum(map(len, f.values())) / units} for d, (units, f) in by.items()]
        out.sort(key=lambda r: (-r["share"], r["paper"]))
        return out

    def _paper(self, c, doc: int) -> dict:
        folders = dict(self.roots)
        at = c.execute("SELECT root, path FROM files WHERE doc_id=? ORDER BY root, path",
                       (doc,)).fetchall()
        sha, kind, units = c.execute("SELECT sha, kind, units FROM docs WHERE id=?",
                                     (doc,)).fetchone()
        out = {"paper": at[0][1], "folder": at[0][0], "file": str(folders[at[0][0]] / at[0][1]),
               "sha256": sha, "parts_total" if kind == "text" else "pages_total": units}
        if len(at) > 1:
            out["same_bytes_at"] = [p for _, p in at[1:]]
        return out

    @staticmethod
    def _page(kind: str, n: int, printed: Optional[str], flag: Optional[str], by_model: int,
              text: str) -> dict:
        if kind == "photos":
            return {"page": n, "printed_page": printed, "photos": _PHOTO.findall(text),
                    "caution": PHOTO_CAUTION, **({"unreadable": flag} if flag else {})}
        if kind == "text":
            return {"part": n, "lines": "%d-%d" % ((n - 1) * SPLIT_LINES + 1, n * SPLIT_LINES),
                    **({"caution": SCAN_CAUTION} if by_model else {})}
        out: dict = {"page": n}
        if printed:
            out["printed_page"] = printed
        if flag:
            out["unreadable"] = flag
        if by_model:
            out["caution"] = SCAN_CAUTION
        return out

    def search(self, query: str, within: str = "page", path_glob: Optional[str] = None,
               limit: int = 20, offset: int = 0) -> dict:
        if not 0 <= limit <= MAX_LIMIT or offset < 0:
            raise RepoError("limit %d, offset %d" % (limit, offset),
                            "limit is 0 to %d and offset is 0 or more" % MAX_LIMIT)
        query = clean(query)
        match, words = fts_query(query)
        self._ready()
        state = self._state()
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            self._scope(c, path_glob)
            try:
                if within == "paper":
                    c.execute("CREATE TEMP TABLE hit AS SELECT w.rowid AS doc, 0 AS unit, w.rank AS "
                              "rank FROM whole w JOIN sel ON sel.id=w.rowid WHERE whole MATCH ?",
                              (match,))
                else:
                    c.execute("CREATE TEMP TABLE hit AS SELECT u.doc_id AS doc, u.id AS unit, w.rank "
                              "AS rank FROM words w JOIN units u ON u.id=w.rowid JOIN sel ON "
                              "sel.id=u.doc_id WHERE words MATCH ?", (match,))
            except sqlite3.OperationalError as exc:
                if "fts5" not in str(exc) and "no such column" not in str(exc):
                    raise
                raise RepoError("the query is not valid: %s" % exc,
                                'words, "a phrase", NEAR(a b, 10), prefix*, and AND / OR / NOT '
                                "in capitals between terms")
            total, papers = c.execute("SELECT count(*), count(DISTINCT doc) FROM hit").fetchone()
            results = []
            for doc, unit in c.execute("SELECT doc, unit FROM hit ORDER BY rank, doc, unit LIMIT ? "
                                       "OFFSET ?", (limit, offset)).fetchall():
                r = self._paper(c, doc)
                if within == "paper":
                    r["best_pages"] = self._best_pages(c, doc, match, query, words)
                else:
                    *page, text = c.execute(
                        "SELECT d.kind, u.n, u.printed, u.flag, u.by_model, w.text FROM units u JOIN docs d ON "
                        "d.id=u.doc_id JOIN words w ON w.rowid=u.id WHERE u.id=?", (unit,)).fetchone()
                    r.update(self._page(*page, text), excerpt=excerpt(text, query, words))
                results.append(r)
            searched = self._searched(c, path_glob, full=total == 0)
        return {"query": query, "within": within, "total": total, "papers": papers,
                "returned": len(results), "offset": offset,
                "truncated": max(0, total - offset - len(results)), "results": results,
                "complete": not state and not searched["papers_not_read"],
                **({"incomplete": state} if state else {}), "searched": searched}

    def _best_pages(self, c, doc: int, match: str, query: str, words: list[str]) -> list[dict]:
        """Up to 3 pages: ones that match the whole query, else ones with the most of its words."""
        for m in (match, " OR ".join('"%s"' % w for w in words)):
            rows = c.execute(
                "SELECT d.kind, u.n, u.printed, u.flag, u.by_model, w.text FROM words w JOIN units u ON "
                "u.id=w.rowid JOIN docs d ON d.id=u.doc_id WHERE words MATCH ? AND w.rowid BETWEEN "
                "(SELECT min(id) FROM units WHERE doc_id=?) AND (SELECT max(id) FROM units WHERE "
                "doc_id=?) ORDER BY w.rank LIMIT 3", (m, doc, doc)).fetchall()
            if rows:
                return [{**self._page(*r), "excerpt": excerpt(r[-1], query, words)} for r in rows]
        return []                                   # matched on the file name alone

    def papers(self, path_glob: Optional[str] = None, unreadable_only: bool = False,
               limit: int = 200, offset: int = 0) -> dict:
        if not 0 <= limit <= MAX_LISTED or offset < 0:
            raise RepoError("limit %d, offset %d" % (limit, offset),
                            "limit is 0 to %d and offset is 0 or more" % MAX_LISTED)
        self._ready()
        state = self._state()
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            self._scope(c, path_glob)
            bad = {r["paper"]: r for r in self._unreadable(c)}
            docs = [d for (d,) in c.execute("SELECT s.id FROM sel s JOIN files f ON f.doc_id=s.id "
                                            "GROUP BY s.id ORDER BY min(f.path)")]
            if unreadable_only:
                docs = [d for d in docs if self._paper(c, d)["paper"] in bad]
            out = []
            for d in docs[offset:offset + limit]:
                r = self._paper(c, d)
                b = bad.get(r["paper"])
                if b:
                    r["unreadable_pages"] = {k: v for k, v in b.items() if k in ("little_text", "garbled", "not_read")}
                out.append(r)
            searched = self._searched(c, path_glob, full=False)
        return {"total": len(docs), "returned": len(out), "offset": offset,
                "truncated": max(0, len(docs) - offset - len(out)), "papers": out,
                "complete": not state and not searched["papers_not_read"],
                **({"incomplete": state} if state else {}), "searched": searched}

    def read(self, paper: str, page: int, pages: int = 1) -> dict:
        if page < 1 or not 1 <= pages <= MAX_READ_PAGES:
            raise RepoError("page %d, pages %d" % (page, pages),
                            "page is 1 or more and pages is 1 to %d" % MAX_READ_PAGES)
        self._ready()
        with closing(self._connect()) as c:
            c.execute("BEGIN")
            sha = paper.lower() if re.fullmatch(r"[0-9a-fA-F]{12,64}", paper) else None
            docs = c.execute(
                "SELECT DISTINCT d.id FROM docs d JOIN files f ON f.doc_id=d.id WHERE f.path=? OR "
                "(? IS NOT NULL AND d.sha GLOB ?)", (paper, sha, (sha or "") + "*")).fetchall()
            if len(docs) != 1:
                raise RepoError("%r names %d indexed papers" % (paper, len(docs)),
                                "paper is a path exactly as a result gives it, or 12 or more "
                                "characters of its sha256", "validation")
            doc = docs[0][0]
            kind, units, error = c.execute("SELECT kind, units, error FROM docs WHERE id=?",
                                           (doc,)).fetchone()
            if error:
                raise RepoError("%s could not be read: %s" % (paper, error),
                                "a paper that status() does not list as not read", "unavailable")
            if page > units:
                raise RepoError("%s has %d %s" % (paper, units, "parts" if kind == "text" else "pages"),
                                "page is 1 to %d" % units, "validation")
            rows = c.execute("SELECT d.kind, u.n, u.printed, u.flag, u.by_model, w.text FROM units u JOIN docs d "
                             "ON d.id=u.doc_id JOIN words w ON w.rowid=u.id WHERE u.doc_id=? AND "
                             "u.n BETWEEN ? AND ? ORDER BY u.n",
                             (doc, page, page + pages - 1)).fetchall()
            head = self._paper(c, doc)
        return {**head, "text_is": "extracted by program: formulas and layout may be wrong, so "
                "check the page itself before quoting",
                "content": [{**self._page(*r), "text": r[-1]} for r in rows]}

    def status(self) -> dict:
        with closing(self._connect()) as c:
            docs, units = c.execute("SELECT (SELECT count(*) FROM docs), (SELECT count(*) FROM units "
                                    "u JOIN docs d ON d.id=u.doc_id WHERE d.kind='pdf')").fetchone()
            files = c.execute("SELECT count(*) FROM files").fetchone()[0]
            flags = dict(c.execute("SELECT flag, count(*) FROM units WHERE flag IS NOT NULL GROUP BY 1"))
            failed = self._failed(c, None)
        return {"folders": [{"name": n, "path": str(p)} for n, p in self.roots], "papers": docs,
                "files": files, "pdf_pages": units, "pdf_pages_unreadable": flags,
                "papers_not_read": failed, "checked_at": self._checked, **self._state(),
                "pdftotext": self.pdftotext, "index_path": str(self.db_path),
                "index_bytes": self.db_path.stat().st_size}
