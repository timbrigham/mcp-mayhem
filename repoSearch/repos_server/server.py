"""FastMCP server: search over pinned versions of public git repositories, and over local papers.

Run:
    python -m repos_server.server
    # REPOSEARCH_HOME   index and git copies (default ~/repoSearch, NOT under AppData: see HOME)
    #                   papers.json there names the paper folders (see papers.sample.json)
    # REPOSEARCH_HOST   must be loopback (default 127.0.0.1); REPOSEARCH_PORT (default 8018)

⚠ THE MODULE PATH ``repos_server`` IS LOAD-BEARING: the supervisor identifies a server by a
command-line substring and force-kills every match, so it must not contain, or be contained in,
any other entry's match.

The HTTP call log is forced off, as in notesSearch: queries say what is being researched, and
`.mcp-local` is pushed off this machine by the backup.
"""

from __future__ import annotations

import functools
import ipaddress
import os
import sys
import threading
from pathlib import Path
from typing import Literal, Optional

import anyio.to_thread
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcpcommon.calllog import serve as _serve_with_call_log  # noqa: E402
from mcpcommon.iserror import install as _install_is_error, install_resource_classification  # noqa: E402

from repos_core.gitstore import GitStore, RepoError  # noqa: E402
from repos_core.index import Index, MAX_COPY_BYTES  # noqa: E402
from repos_core.papers import Papers  # noqa: E402
from repos_server.results import (AddResult, AllResult, CompareResult, LocateResult,  # noqa: E402
                                  PaperReadResult, PaperSearchResult, PapersResult, ReadResult,
                                  ScanResult, SearchResult, StatusResult, VersionsResult)

HERE = Path(__file__).resolve().parents[1]
# ⚠ NOT UNDER %LOCALAPPDATA%. Measured 2026-12-24: a Microsoft Store Python has its AppData writes
# redirected into its own package folder, while the git processes it starts write to the real one.
# The index and the copies landed in two places, status() named a path where no index was, and
# uninstalling that Python would have deleted the index.
HOME = Path(os.environ.get("REPOSEARCH_HOME") or Path.home() / "repoSearch")
HOST = os.environ.get("REPOSEARCH_HOST", "127.0.0.1")

try:
    _loopback = HOST == "localhost" or ipaddress.ip_address(HOST).is_loopback
except ValueError:
    _loopback = False
if not _loopback:
    raise SystemExit("repoSearch refuses REPOSEARCH_HOST=%r: it binds loopback only "
                     "(127.0.0.1, ::1 or localhost)" % HOST)

mcp = FastMCP(
    "repoSearch",
    instructions="""Two libraries of references, searched separately or together: pinned
versions of public git repositories, and local papers (PDFs, saved web pages and text files).

"HAS ANYONE DONE THIS?": search_all(query) asks both and answers in two sections.
PAPERS: search_papers(query) gives the paper, the page and an excerpt. within='paper' lets the
words fall on different pages and also searches file names. The text is extracted by program: it
finds the page, and the page itself is the evidence. Formulas can be lost or changed.
On zero results `searched.mostly_unreadable` names the papers with more than half their pages
unreadable (scans, broken fonts); `papers_not_read` lists those that could not be read at all.

REPOSITORIES. Several versions of one repository sit side by side. Everything is identified by
repo + full commit id + path, and by the file's git blob id.

START HERE for code: search(query). Words are ANDed within a file; "exact phrase"; NEAR(a b, 10);
prefix*; OR / NOT in capitals. Case and accents are ignored. camelCase names match whole and in
parts: `positively expansive` finds isPositivelyExpansive. There is no stemming.

VERSIONS: all are searched by default. Each result is one distinct file content, with the
places that hold it (the total, and the first 20), and `not_in_versions` for searched versions of
those repos that do not hold those exact contents (they may hold an edited copy, which is its own
result).

NOT FOUND: quote `searched` with it. On zero results it lists every repo@commit searched. It
says nothing about other repositories or other commits. `complete: false` means versions are
still being indexed, or that a file was not read.

A THEOREM BY NAME: find_declaration(name) gives its whole statement, line and outer context.
LINES BY PATTERN: search_lines(query, pattern) keeps matching lines and counts the files without one.

ONE FILE: read_file(repo, commit, path) for text; locate(...) gives its places and the blob id,
and still answers when the local copy has been deleted.

Only add_versions changes the index; read_file with allow_fetch=true may download that one file.
Nothing downloaded is ever executed.""",
    host=HOST,
    port=int(os.environ.get("REPOSEARCH_PORT", "8018")),
)

_install_is_error(mcp)
install_resource_classification(mcp)

_READ = dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)

_INDEX: Optional[Index] = None
_LOCK = threading.Lock()
_PAPERS: Optional[Papers] = None
_PAPERS_LOCK = threading.Lock()


def index() -> Index:
    global _INDEX
    with _LOCK:
        if _INDEX is None:
            limit = float(os.environ.get("REPOSEARCH_MAX_COPIES_GB") or MAX_COPY_BYTES / 1e9)
            _INDEX = Index(HOME / "index.sqlite3", GitStore(HOME / "copies"),
                           max_copies=int(limit * 1e9))
        return _INDEX


def papers_index() -> Papers:
    global _PAPERS
    with _PAPERS_LOCK:
        if _PAPERS is None:
            _PAPERS = Papers(HOME / "papers.sqlite3", HOME / "papers.json")
        return _PAPERS


async def _guard(tool: str, *args, of=index, **kwargs) -> dict:
    try:
        return {"ok": True, **await anyio.to_thread.run_sync(
            lambda: functools.partial(getattr(of(), tool), *args, **kwargs)())}
    except RepoError as exc:
        return {"ok": False, "error_type": exc.error_type, "error": str(exc),
                "satisfied_when": exc.satisfied_when}


@mcp.tool(title="Search papers and repositories", annotations=ToolAnnotations(
    title="Search papers and repositories", **_READ))
async def search_all(query: str, limit: int = 10) -> AllResult:
    """Ask both libraries at once. `papers` is what search_papers(query) answers, by page, and
    `repositories` is what search(query) answers, by file. They are never mixed or ranked against
    each other, and each has its own total and its own `searched`.

    If one library cannot answer, its section holds ok: false with the reason and `complete` is
    false: that is not a "not found". For filters or more results, call the two tools themselves."""
    out: dict = {}

    async def ask(key, **kw):
        out[key] = await _guard("search", query, limit=limit, **kw)
    async with anyio.create_task_group() as tg:
        tg.start_soon(functools.partial(ask, "papers", of=papers_index))
        tg.start_soon(functools.partial(ask, "repositories"))
    if not any(r["ok"] for r in out.values()):
        return out["repositories"]
    return {"ok": True, "query": query, "complete": all(r.get("complete") for r in out.values()),
            "papers": out["papers"], "repositories": out["repositories"]}


@mcp.tool(title="Search papers", annotations=ToolAnnotations(title="Search papers", **_READ))
async def search_papers(query: str, within: Literal["page", "paper"] = "page",
                        path_glob: Optional[str] = None, limit: int = 20,
                        offset: int = 0) -> PaperSearchResult:
    """Find pages of local papers holding the words of `query`, best match first. Query syntax is
    that of search(): words are ANDed, "exact phrase", NEAR(a b, 10), prefix*, OR / NOT.

    within='page' (default): all words on one page, one result per page. within='paper': anywhere
    in one paper or in its file name, one result per paper with up to 3 best_pages. Use it for
    "do we have a paper about this", and for a phrase that may run over a page end.

    Each result: paper (path in its folder), file, sha256, page (position in the PDF),
    printed_page when the number was found on the page and fits its neighbours, and an excerpt.
    Text files and saved web pages have `part` and `lines` (200 a part; for a web page, lines of its
    text, not of its source). Book pages photographed and read by a model (a file named OCR.md) are
    one result per printed page, naming its `photos`, with a `caution`: NEVER quote that text, it can
    be wrong where it looks right; open the photo. There `page` is the position in that file. A scanned PDF page read
    by a model carries a `caution` too: the same holds, open the page. `path_glob` is case-sensitive, and `*` crosses folders ('*cantor*').

    `total` counts pages (or papers), `papers` distinct papers. A new file in the folder is found
    by the next search; `complete: false` means some file was not read. Words split at a line end
    are joined. The text is extracted by program, so open the page before quoting it.

    NOT FOUND: quote `searched`. It counts papers and pages, and pages that cannot be searched
    (`little_text`: scans and nearly blank pages; `garbled`: unusable letters, or mostly formulas),
    and photographed pages the model could not read (`not_read`).
    On zero results it names the papers with more than half their pages like that, and counts the
    others that have some; papers(unreadable_only=true) lists every such page. `file_types_not_searched` counts the rest, such as images."""
    return await _guard("search", query, of=papers_index, within=within, path_glob=path_glob,
                        limit=limit, offset=offset)


@mcp.tool(title="Read pages of a paper", annotations=ToolAnnotations(
    title="Read pages of a paper", **_READ))
async def read_paper(paper: str, page: int, pages: int = 1) -> PaperReadResult:
    """Extracted text of up to 10 pages. `paper` is the path from a result, or its sha256 (12 or
    more characters). `page` is the position in the PDF, or the part of a text file. Formulas and
    layout may be wrong: use it to decide which page to open, not to quote from."""
    return await _guard("read", paper, page, of=papers_index, pages=pages)


@mcp.tool(title="List papers", annotations=ToolAnnotations(title="List papers", **_READ))
async def papers(path_glob: Optional[str] = None, unreadable_only: bool = False,
                 limit: int = 200, offset: int = 0) -> PapersResult:
    """The papers held, by path: file, sha256, number of pages, other files with the same bytes,
    and which pages cannot be searched. `path_glob` as in search_papers(). `unreadable_only` keeps
    the papers that have such pages."""
    return await _guard("papers", of=papers_index, path_glob=path_glob,
                        unreadable_only=unreadable_only, limit=limit, offset=offset)


@mcp.tool(title="Search repositories", annotations=ToolAnnotations(title="Search repositories", **_READ))
async def search(query: str, repos: Optional[list[str]] = None,
                 versions: Optional[list[str]] = None, path_glob: Optional[str] = None,
                 limit: int = 20, offset: int = 0) -> SearchResult:
    """Find files holding the words of `query`, best match first.

      bijective one sided shift    all words, anywhere in one file, in any order
      "one sided shift"            the phrase; also inside a camelCase name (oneSidedShift)
      NEAR(shift expansive, 10)    within 10 words of each other
      expansiv*                    prefix;  a OR b;  a NOT b

    A phrase or NEAR matches words as written, or the parts of one camelCase name, not a mix.
    A name with `_`, `.` or `-` is matched as a phrase of its pieces. Files over 256 KB are
    matched in 200-line parts (`matched_part`), so there all words must fall in one part.

    `repos`: owner/name list. `versions`: commit ids (7 or more characters). An unknown one is a
    refusal, never an empty result. `path_glob` is case-sensitive and `*` crosses folders
    ('*.lean', 'Mathlib/*').

    Each result: blob, places (repo, commit, path, url; first 20 of places_total),
    not_in_versions, copy_held, and up to 4 best lines with line numbers (absent when the local
    copy was deleted). `total` is exact; `limit=0` returns the count only.

    `searched`: versions and files covered, files of unindexed types, and versions_digest, which
    is equal for two searches over the same set of versions. version_list is given when nothing
    was found or 10 or fewer versions were searched."""
    return await _guard("search", query, repos=repos, versions=versions, path_glob=path_glob,
                        limit=limit, offset=offset)


@mcp.tool(title="Find a declaration", annotations=ToolAnnotations(title="Find a declaration", **_READ))
async def find_declaration(name: Optional[str] = None,
                           match: Literal["exact", "prefix", "suffix", "contains"] = "exact",
                           words: Optional[str] = None, pattern: Optional[str] = None,
                           ignore_case: bool = False, repos: Optional[list[str]] = None,
                           versions: Optional[list[str]] = None, path_glob: Optional[str] = None,
                           limit: int = 20, offset: int = 0) -> ScanResult:
    """Theorems, definitions and other named declarations in Lean, Rocq, Agda and Metamath, each
    with its whole statement. Give `name`, `words`, or both.

    `name` is case-sensitive; `bar` also finds a declaration written `Foo.bar`, and `Foo.bar` finds `bar` inside
    `namespace Foo` (not in Metamath). match='suffix'
    ('_iff_mp') and 'contains' test the written name, but only in files where that part starts a
    word or camelCase part somewhere, so a part from mid-word can be missed. `words` is a search()
    query used to narrow a common name; in a file over 256 KB the words and the name must stand in
    the same 200 lines.
    `pattern` is a Python regular expression tried on the whole statement, from its keyword or
    name, with line breaks as single spaces: `↔ LEM` is found on whatever line it stands.

    Each result: place (first of places_total), name, kind, line, start_line to end_line,
    statement, statement_complete with ended_by, comment above it, namespace, and outer_context:
    enclosing `variable`, `Context` or module-parameter text AS WRITTEN, not resolved, so check
    whether the statement uses it. Metamath gives `hypotheses` ($e) and `distinct` ($d), looking
    back at most 200,000 characters. A definition comes without its body, a structure without its
    fields. statement_complete is false when nothing recognized as an end was found, when the text
    stops on a common operator, or when it was cut at 200 lines or 20,000 characters. True is no
    guarantee: an end can be misjudged, so check the source before quoting.

    `total` is exact when `complete` is true. Found by pattern, not by a compiler: declarations
    made by macros, unusual keywords or notation are missed. Commented-out ones are skipped.
    At most 60,000 files are read; a broader request is refused with the count."""
    return await _guard("find_declaration", name, match=match, words=words, pattern=pattern,
                        ignore_case=ignore_case, repos=repos, versions=versions,
                        path_glob=path_glob, limit=limit, offset=offset)


@mcp.tool(title="Search lines by pattern", annotations=ToolAnnotations(
    title="Search lines by pattern", **_READ))
async def search_lines(query: str, pattern: str, ignore_case: bool = False,
                       repos: Optional[list[str]] = None, versions: Optional[list[str]] = None,
                       path_glob: Optional[str] = None, limit: int = 50,
                       offset: int = 0) -> ScanResult:
    """Lines matching `pattern` in the files that match `query`. `query` is as in search() and picks
    the files; `pattern` is a Python regular expression tried on ONE LINE at a time, so a statement
    that spans lines needs find_declaration(words=..., pattern=...) instead.

    `total` counts matching lines; at most 200 are listed per file. files_with_words = files_with_match + files_without_match +
    files_without_copy (contents not held, so not read) + files_not_reached (time ran out after
    about 40 s). `complete` is false if any file was not read. At most 60,000 files are read; a
    broader request is refused with the count."""
    return await _guard("search_lines", query, pattern, ignore_case=ignore_case, repos=repos,
                        versions=versions, path_glob=path_glob, limit=limit, offset=offset)


@mcp.tool(title="Locate a file", annotations=ToolAnnotations(title="Locate a file", **_READ))
async def locate(repo: Optional[str] = None, commit: Optional[str] = None,
                 path: Optional[str] = None, blob: Optional[str] = None) -> LocateResult:
    """Every indexed place (repo, commit, path, url) holding one exact file. Give repo, commit
    and path, or a full git blob id. Answers from the index alone, so it still works after the
    local copy was deleted (`copy_held` false). Covers every file of a version, including types
    that are not searchable (`index_state`)."""
    return await _guard("locate", repo=repo, commit=commit, path=path, blob=blob)


@mcp.tool(title="Read a pinned file", annotations=ToolAnnotations(
    title="Read a pinned file", readOnlyHint=True, destructiveHint=False, idempotentHint=True,
    openWorldHint=True))
async def read_file(repo: str, commit: str, path: str, start_line: int = 1,
                    end_line: Optional[int] = None, allow_fetch: bool = False) -> ReadResult:
    """Text of one file at one pinned version, at most 2,000 lines a call. The bytes are checked
    against the recorded blob id. If the local copy is gone, this refuses unless
    allow_fetch=true, which downloads that one file from GitHub."""
    return await _guard("read_file", repo, commit, path, start_line=start_line,
                        end_line=end_line, allow_fetch=allow_fetch)


@mcp.tool(title="List versions", annotations=ToolAnnotations(title="List versions", **_READ))
async def versions(repo: Optional[str] = None) -> VersionsResult:
    """Indexed versions, of one repo or of all: commit id, commit date, labels (why or from which
    branch it was added), file counts, and whether a local copy is held. `unavailable` lists
    versions that were asked for and that GitHub did not supply, with the date and reason."""
    return await _guard("versions", repo)


@mcp.tool(title="Compare two versions", annotations=ToolAnnotations(title="Compare two versions", **_READ))
async def compare(repo: str, a: str, b: str, path_glob: Optional[str] = None,
                  limit: int = 200) -> CompareResult:
    """Which files differ between two indexed versions of one repo: added, removed or changed
    going from a to b, with both blob ids. path_glob='exact/path.lean' answers whether one file
    changed. A renamed file shows as removed plus added."""
    return await _guard("compare", repo, a, b, path_glob=path_glob, limit=limit)


@mcp.tool(title="Index status", annotations=ToolAnnotations(title="Index status", **_READ))
async def status() -> StatusResult:
    """Sizes, the queue of versions waiting to be indexed, and every request that failed (with
    the reason) and was not requested again. `papers` holds the same for the paper folders."""
    out = await _guard("status")
    return {**out, "papers": await _guard("status", of=papers_index)} if out["ok"] else out


class VersionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo: str = Field(description="GitHub owner/name")
    ref: str = Field(description="commit id (full, or 7+ characters), branch, tag, or HEAD")
    label: Optional[str] = Field(default=None, max_length=200,
                                 description="why this version is kept, e.g. what cites it")


@mcp.tool(title="Add versions", annotations=ToolAnnotations(
    title="Add versions", readOnlyHint=False, destructiveHint=False, idempotentHint=True,
    openWorldHint=True))
async def add_versions(items: list[VersionRequest]) -> AddResult:
    """Queue versions to download from GitHub and index, up to 500 a call. Returns at once;
    status() reports the outcome. Never replaces a version. A branch, tag or HEAD is resolved to
    its commit when it runs, and kept as a dated label. A short id is accepted only if it matches
    exactly one commit on the repo's branches and tags. Only searchable file types are
    downloaded."""
    return await _guard("add_versions", [i.model_dump() for i in items])


@mcp.resource("docs://reposearch/readme", name="repoSearch README",
              title="repoSearch - reference repositories and papers",
              description="How versions and papers are identified, what is searched, and the limits.",
              mime_type="text/markdown")
def _readme() -> str:
    try:
        return (HERE / "README.md").read_text(encoding="utf-8")
    except OSError as exc:
        return "README could not be read: %s" % exc


def main() -> None:
    os.environ["ZPLOG_ENABLED"] = "0"          # see the module docstring
    # One thread each, so a repository download of an hour cannot hold up a new paper.
    for of, name in ((index, "repoSearch-indexer"), (papers_index, "repoSearch-papers")):
        try:
            threading.Thread(target=of().run_background, args=(threading.Event(),), daemon=True,
                             name=name).start()
        except RepoError:
            pass                                # served as a refusal on every call to that index
    _serve_with_call_log(mcp, "repoSearch")


if __name__ == "__main__":
    main()
