"""FastMCP server: full-text search over private notes, served to THIS HOST only.

Run:
    python -m notes_server.server
    # NOTESSEARCH_CONFIG  roots JSON (default %LOCALAPPDATA%\\notesSearch\\roots.json);
    #                     shape: notesSearch/config/roots.sample.json
    # NOTESSEARCH_DB      the index (default %LOCALAPPDATA%\\notesSearch\\index.sqlite3);
    #                     refused inside any indexed root or any git work tree
    # NOTESSEARCH_HOST    must be loopback (default 127.0.0.1); NOTESSEARCH_PORT (default 8016)

Built 2026-12-03 at Tim's request; the requirements are zp-main's of 2026-12-03 02:00 UTC
(msg 942f6f45). See notes_core/index.py for why markdown-vault-mcp was declined.

⚠ THE MODULE PATH ``notes_server`` IS LOAD-BEARING. The supervisor identifies a server by
process name plus a command-line substring and force-kills every match; ``notes_server.server``
neither contains nor is contained in any other entry's match.

⛔ THE HTTP CALL LOG IS FORCED OFF HERE, NOT LEFT TO ENV. `mcpcommon.calllog` records response
BODIES into `.mcp-local/`, and every response from this server is private note text. `.mcp-local`
is pushed to GitHub by the supervisor's backup, so leaving the log on would ship snippets of
the notes off the host every thirty minutes.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import sys
import threading
from pathlib import Path
from typing import Optional

import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from notes_core.index import NotesError, Store  # noqa: E402
from notes_server.results import ReindexResult, SearchResult, StatusResult  # noqa: E402

HERE = Path(__file__).resolve().parents[1]
_LOCAL = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "notesSearch"
CONFIG_PATH = Path(os.environ.get("NOTESSEARCH_CONFIG") or _LOCAL / "roots.json")
DB_PATH = Path(os.environ.get("NOTESSEARCH_DB") or _LOCAL / "index.sqlite3")
HOST = os.environ.get("NOTESSEARCH_HOST", "127.0.0.1")


def _require_loopback(host: str) -> None:
    """"Accessible just on this host" is enforced here, not trusted to a firewall."""
    try:
        ok = host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = False
    if not ok:
        raise SystemExit("notesSearch refuses NOTESSEARCH_HOST=%r: it serves private notes and "
                         "binds loopback only (127.0.0.1, ::1 or localhost)" % host)


_require_loopback(HOST)

mcp = FastMCP(
    "notesSearch",
    instructions="""Full-text search over private notes on this host (FTS5, read-only on
the notes). status() lists the configured roots and how fresh each is.

START HERE: search(query). Bare words are ANDed; "exact phrase"; NEAR(a b, 10); prefix*;
OR / NOT in capitals; a hyphenated word goes in quotes. mode='stem' adds stemming,
mode='substring' matches a literal string (use it for symbols such as ⊥). Narrow with
roots=[...] and path_glob ('notes/tim_rulings_*.md', '**/future-research/**').

SCOPE: every answer carries `searched` (a generated statement of exactly which roots, rules,
file count and content-hash time were searched, plus scope_digest and content_digest). Quote it
with any "not located". status() carries the same block for the whole index.

HONEST COUNTS: `total` is exact and independent of `limit`; `truncated` counts what was not
returned. `complete: false` means a root is stale or skipped files: read `coverage`. A root
that was never indexed or is missing is a REFUSAL, never an empty list.

FRESHNESS: files are identified by content (SHA-256 of the bytes on disk). A background pass
hashes every file every rescan; `verified_at` per root is the last such pass, and a root goes
`stale` when that is old. By default a search first hashes any file whose size or timestamp
moved (fresh=true), so a note saved a moment ago is found. reindex() hashes everything now.

Phrase and NEAR match within one paragraph (a block of non-blank lines, at most 40).
Results give file path, line number and the file's sha256; open the file to read the
surrounding context.""",
    host=HOST,
    port=int(os.environ.get("NOTESSEARCH_PORT", "8016")),
)

_install_is_error(mcp)
install_resource_classification(mcp)

# openWorldHint FALSE: nothing here touches a network. readOnlyHint TRUE: the only thing written
# is the server's own index, never a note.
_READ = dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

_STORE: Optional[Store] = None
_STORE_ERROR: Optional[NotesError] = None


def store() -> Store:
    """Built lazily, so a bad config is SERVED as a `config` refusal instead of a server that
    will not start (which the supervisor would restart in a loop)."""
    global _STORE, _STORE_ERROR
    if _STORE is None:
        try:
            _STORE = Store(CONFIG_PATH, DB_PATH)
            _STORE_ERROR = None
        except NotesError as exc:
            _STORE_ERROR = exc
            raise
    return _STORE


def _refusal(exc: NotesError) -> dict:
    return {"ok": False, "error_type": exc.error_type, "error": str(exc),
            "satisfied_when": exc.satisfied_when}


async def _guard(tool: str, *args, **kwargs) -> dict:
    try:
        fn = getattr(store(), tool)
        return {"ok": True, **await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))}
    except NotesError as exc:
        return _refusal(exc)


@mcp.tool(title='Search notes', annotations=ToolAnnotations(title='Search notes', **_READ))
async def search(query: str, mode: str = "words", roots: Optional[list[str]] = None,
                 path_glob: Optional[str] = None, limit: int = 20, offset: int = 0,
                 group_by_file: bool = False, fresh: bool = True) -> SearchResult:
    """Search the indexed notes.

    `query`, modes 'words' (default) and 'stem', is FTS5 syntax, case-insensitive:
      four poles          both words, anywhere in one paragraph
      "four poles"        the exact phrase
      NEAR(bounce epsilon, 10)   within 10 words of each other
      reconstr*           prefix
      ruling OR rulings   / NOT   (operators in CAPITALS)
      "first-steps"       a word with a hyphen or punctuation MUST be quoted
    'words' does no stemming ('poles' does not find 'pole'); 'stem' does (Porter, English).
    'substring' matches `query` literally, case-insensitive, anywhere: use it for math symbols
    (⊥, →) and code fragments, which the word modes split away. ε₀ and ℤ work in every mode.

    `roots` limits to named roots (status() lists them). `path_glob` filters on the path
    relative to its root: `*` stays within a folder, `**/` crosses folders.

    Counts: `total` = matching paragraphs (blocks), `total_files` = distinct files, both exact.
    `truncated` = results not returned. `group_by_file` returns one row per file with its
    paragraph count, ordered by count. `limit=0` returns counts only.

    Each result: root, path, abs_path, sha256 (of the file bytes that were indexed), line (where
    a query term appears; `line_located` false means only the paragraph's first line is known),
    block [first, last], snippet.

    `searched` states WHAT WAS SEARCHED, WHEN, on every answer; quote it with any "not located":
      statement       generated sentence: each root's path, include, exclude, file count and
                      last full content hash (UTC), any path_glob, and declared exclusions
      files_searched  files in the searched selection (after roots and path_glob)
      scope_digest    SHA-256 of the selection RULES (roots, include, exclude, path_glob);
                      equal = same rules. Query and mode are not in it.
      content_digest  SHA-256 over (root, path, sha256) of every searched file; equal = the
                      same files with the same bytes.
    `coverage[root].declared_out_of_scope` is config PROSE, not a checked rule.

    `complete` false = a root is stale or files were skipped; see `coverage`. `fresh` (default)
    first hashes every file whose size or timestamp moved, so files saved a moment ago are
    included. An edit that keeps both size and timestamp is caught by the next full hash pass
    (`coverage[root].verified_at`), or now by reindex()."""
    return await _guard("search", query, mode=mode, roots=roots, path_glob=path_glob,
                        limit=limit, offset=offset, group_by_file=group_by_file, fresh=fresh)


@mcp.tool(title='Index status', annotations=ToolAnnotations(title='Index status', **_READ))
async def status() -> StatusResult:
    """Every configured root: state (indexed, stale, never_indexed, missing, error), as_of (last
    completed scan, UTC), verified_at (last pass that hashed every file, UTC; `stale` keys to
    this), file count, skipped files with reasons, include/exclude globs. Also the index path and
    size, and how many files were not valid UTF-8 (indexed with replacements)."""
    return await _guard("status")


@mcp.tool(title='Rescan now', annotations=ToolAnnotations(title='Rescan now', **_READ))
async def reindex(roots: Optional[list[str]] = None) -> ReindexResult:
    """Rescan roots now (all by default), HASHING EVERY FILE, so an edit that kept the size and
    timestamp is caught. Only files whose SHA-256 changed are re-indexed. Reports per root:
    files, hashed, changed, touched (timestamp moved, content did not), stat_blind (content
    changed with size and timestamp unchanged), removed, skipped, verified."""
    try:
        s = store()
        names = s._resolve_roots(roots)
        scans = await anyio.to_thread.run_sync(functools.partial(s.scan, names))
    except NotesError as exc:
        return _refusal(exc)
    return {"ok": True, "scans": scans}


@mcp.resource(
    "docs://notessearch/readme",
    name="notesSearch README",
    title="notesSearch - private notes full-text search",
    description="What is indexed, the guarantees (read-only, on-host), and the query syntax.",
    mime_type="text/markdown",
)
def _readme() -> str:
    path = HERE / "README.md"
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        return "README could not be read at %s: %s" % (path, exc)


def main() -> None:
    os.environ["ZPLOG_ENABLED"] = "0"          # see the module docstring: bodies are private
    stop = threading.Event()
    try:
        s = store()
        threading.Thread(target=s.run_background, args=(stop,), daemon=True,
                         name="notesSearch-rescan").start()
    except NotesError:
        pass                                    # served as a `config` refusal on every call
    _serve_with_call_log(mcp, "notesSearch")


if __name__ == "__main__":
    main()
