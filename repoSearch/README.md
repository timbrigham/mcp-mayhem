# repoSearch

An MCP server that searches the text of public GitHub repositories at exact commits. Use it to check
what a repository said at the version you cited, or whether something already exists in a set of
repositories. It does not download whole repositories: of the file contents, adding a version fetches
only the searchable types.

It searches proof-assistant sources (Lean, Agda, Rocq, Isabelle, Metamath), TeX, Markdown and plain
text, not general program code; the exact file types are under Matching. Several versions of one
repository can be held side by side.

## Quick start

Needs Python 3.11 or later, `git` on the path, and the `mcp` package. From this folder:

    python -m pytest -q                 # needs pytest; uses a local git repository, no network
    python -m repos_server.server       # http://127.0.0.1:8018/mcp, this host only

Connect an MCP client, call `add_versions`, and search once `status()` shows it done:

    add_versions(items=[{"repo": "owner/name", "ref": "<commit id, branch or tag>"}])
    search(query="\"one sided shift\"")

[`mcpSupervisor`](../mcpSupervisor/) can keep it running on Windows.

## How a file is identified

`owner/repo` + full commit id + path, plus the file's git blob id. Branches, tags and short ids are
resolved to a commit when a version is added and kept only as labels. Adding a version never
replaces another. The same bytes in several versions or forks are indexed once and returned as
one result, with the total number of places and the first 20 of them.

| Table | One row per |
|---|---|
| `repos`, `versions`, `labels` | repository; repository + commit; why or from where a version was added |
| `files` | version + path, pointing at a blob |
| `blobs`, `units`, `words` | distinct file content; its searchable parts; the FTS5 index |

## Tools

| tool | answers |
|---|---|
| `search(query, repos, versions, path_glob, limit, offset)` | files holding all the words, phrase or `NEAR`, with the best lines |
| `find_declaration(name, match, words, pattern, ...)` | declarations by name or by statement, with the whole statement |
| `search_lines(query, pattern, ...)` | lines matching a regular expression, in the files that match `query` |
| `read_file(repo, commit, path, start_line, end_line, allow_fetch)` | text of one pinned file, checked against its blob id. With `allow_fetch=true` it may download that file into `copies/` |
| `locate(repo, commit, path)` or `locate(blob)` | where one exact file is held: the total, and up to 200 places |
| `versions(repo)` | which versions are held, and their labels |
| `compare(repo, a, b, path_glob)` | which files differ between two versions |
| `status()` | sizes, queue, failed requests |
| `add_versions(items)` | queue versions to fetch and index. The only tool that changes the index |

## Copies

Each repository is a bare partial git clone under `copies/`. Adding a version fetches that commit's
file list, then only files of the searchable types, so PDFs and images are never downloaded.

GitHub's zip archives are not used: an archive is shaped by the repository's
`.gitattributes` (files left out, line endings or text rewritten), so an id computed from one is
not always git's id for the file.

**The index does not depend on the copies.** With a copy's folder deleted, search and `locate` still
answer with repo, commit, path and blob id; unless another held repository's copy has the same
content, `copy_held` turns false and the result loses its matching lines.
`read_file(allow_fetch=true)` fetches one file back for as long as GitHub still supplies it, so a
copy deleted by hand may be the last one there is. Requesting a version that is already indexed does
not download its copy again.

The copies have a limit of 20 GB in total; the index is not counted and never trimmed. Over the
limit, whole copies are removed: leftovers of unfinished downloads first, then the largest. Before a
copy is removed, GitHub is asked for every version held from it, and if any is no longer supplied the
copy stays. If nothing more can be removed, new versions wait and `status()` says so. The limit is
applied between downloads, so one large download can pass it for a while.

Nothing fetched is checked out or executed, and git runs with no user configuration, credential
helper or hooks.

## Matching

- Words are ANDed within a file, case and accents ignored, no stemming.
- camelCase names match whole and in parts: `"one sided shift"` finds `oneSidedShift`.
- A phrase matches words as written, or the parts of one name, not a mix of the two. `NEAR` does not
  mix them either, but among name parts it can reach from one name into the next.
- Files over 256 KB are matched in 200-line parts, because a 50 MB file such as `set.mm`, the main
  Metamath library, would otherwise match almost everything. All the words must fall in one part.
- Searchable types: `.lean .agda .lagda .md .v .thy .mm .tex .txt .rst`. Files of these
  types that are over 60 MB or have binary content are recorded with that reason and not searched.
- Other file types can be located, not searched. Symbolic links and submodules are not recorded at all.

## Declarations and line patterns

`find_declaration` recognizes the common ways that Lean, Rocq, Agda (also `.lagda`, `.lagda.md` and
`.lagda.tex`) and Metamath start a declaration, and looks for the end of its statement. It returns the
statement, the comment above it, the enclosing namespace or module, and the enclosing `variable`,
`Context` or module-parameter text as written; it does not work out which of those the statement uses.
For Metamath it returns the `$e` hypotheses and `$d` conditions in force, looking back at most 200,000
characters. A definition comes without its body and a structure without its fields.

It works by pattern, not by compiling. Declarations made by macros, custom notation or unusual keywords
are missed, and an end can be misjudged without a sign of it, so check a statement at its source before
quoting it. `statement_complete` is false when nothing recognized as an end was found, when the text
stops on `→`, `=` or another common operator, or when the statement was cut at 200 lines or 20,000
characters.

- `match` is `exact`, `prefix`, `suffix` or `contains`. The last two test the written name, but only in
  files where that part starts a word or a camelCase part somewhere.
- `pattern` there is tried on the whole statement with line breaks as spaces. In `search_lines` it is
  tried on one line at a time.
- Both tools read the matching files from the local copies. The result counts files with a match,
  without one, without a copy, and not reached within about 40 seconds; `complete` is false if any file
  was not read. More than 60,000 files is refused: narrow it by repository, path or extra words.
- At most 200 matches are listed per file; `total` counts them all.
- Patterns run in separate processes with a time limit, so a slow one cannot block the server.

## What "not found" covers

Every search answer, from `search`, `find_declaration` and `search_lines`, carries `searched`: versions,
files searched, and files not searched with the reason (for `find_declaration`, only files in its four
languages count as searched). On zero results it lists every `repo@commit`. An unknown repository or
commit is a refusal, never an empty list, and `complete: false` means versions are still queued or, from
the two file-reading tools, that a file was not read. It says nothing about any other repository or
commit.

A version that was asked for and that GitHub did not supply is kept: `versions()` lists it under
`unavailable` with the date and reason, and `locate` or `read_file` on it says so.

## Limits

- GitHub only, public repositories only.
- GitHub also serves commits that exist only in a fork of the repository, so a full id is proof of
  the contents, not proof that the commit is on one of that repository's branches. A short id is
  checked against the branches and tags, unless it matches a version already held; one that matches
  a commit already in the local copy is accepted too.
- Indexing waits when less than 20 GB of disk is free; `status()` shows the request still queued.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `REPOSEARCH_HOME` | `~/repoSearch` | the index and `copies/`. Keep it out of `AppData`: a Microsoft Store Python has its writes there redirected |
| `REPOSEARCH_MAX_COPIES_GB` | `20` | limit on the size of `copies/` |
| `REPOSEARCH_HOST` / `REPOSEARCH_PORT` | `127.0.0.1` / `8018` | loopback only |
