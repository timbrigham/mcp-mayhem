# repoSearch

Search over pinned versions of public git repositories kept as references, served to this host
only. Several versions of one repository sit side by side, and every result can be fetched again
from git without cloning the repository. SQLite FTS5 and the `git` command line; no third-party
dependency beyond the `mcp` SDK every server here uses.

HTTP on `127.0.0.1:8018`, supervised by `mcpSupervisor`.

## How a file is identified

`owner/repo` + full commit id + path, plus the file's git blob id. Branches, tags and short ids are
resolved to a commit when a version is added and kept only as labels. Adding a version never
replaces another. The same bytes in several versions or forks are indexed once and returned as
one result that lists every place.

| Table | One row per |
|---|---|
| `repos`, `versions`, `labels` | repository; repository + commit; why or from where a version was added |
| `files` | version + path, pointing at a blob |
| `blobs`, `units`, `words` | distinct file content; its searchable parts; the FTS5 index |

## Tools

| tool | answers |
|---|---|
| `search(query, repos, versions, path_glob, limit, offset)` | files holding all the words, phrase or `NEAR`, with the best lines |
| `read_file(repo, commit, path, start_line, end_line, allow_fetch)` | text of one pinned file, checked against its blob id |
| `locate(repo, commit, path)` or `locate(blob)` | every indexed place holding one exact file |
| `versions(repo)` | which versions are held, and their labels |
| `compare(repo, a, b, path_glob)` | which files differ between two versions |
| `status()` | sizes, queue, failed requests |
| `add_versions(items)` | the only tool that changes anything: queue versions to fetch and index |

## Copies

Each repository is a bare partial git clone under `copies/`. Adding a version fetches that commit's
file list, then only files of the searchable types, so PDFs and images are never downloaded.

GitHub's zip archives were tried first and rejected: an archive is shaped by the repository's
`.gitattributes` (files left out, line endings or text rewritten), so an id computed from one is
not always git's id for the file.

**A copy can be deleted at any time.** Delete its folder: search and `locate` still answer with
repo, commit, path and blob id, `copy_held` turns false, and `read_file(allow_fetch=true)` fetches
one file back. Requesting a version that is already indexed does not download its copy again.

The copies are kept under 20 GB in total; the index is not counted and never trimmed. Over the
limit, whole copies are removed: leftovers of unfinished downloads first, then the largest. Before a
copy is removed, GitHub is asked for every version held from it, and if any is no longer supplied the
copy stays. If nothing more can be removed, new versions wait and `status()` says so. The limit is
applied between downloads, so one large download can pass it for a while.

Nothing fetched is checked out or executed, and git runs with no user configuration, credentials
or hooks.

## Matching

- Words are ANDed within a file, case and accents ignored, no stemming.
- camelCase names match whole and in parts: `"one sided shift"` finds `oneSidedShift`.
- A phrase or `NEAR` matches words as written, or the parts of one name, not a mix of the two.
- Files over 256 KB are matched in 200-line parts, because a 50 MB file such as Metamath's `set.mm`
  would otherwise match almost everything. All the words must fall in one part.
- Searchable types: `.lean .agda .lagda .md .v .thy .mm .tex .txt .rst`. Other files are recorded and
  can be located, not searched. Files over 60 MB or with binary content are recorded as such.

## What "not found" covers

Every answer carries `searched`: versions, files searched, and files not searched with the reason.
On zero results it lists every `repo@commit`. An unknown repository or commit is a refusal, never an
empty list, and `complete: false` means versions are still queued. It says nothing about any other
repository or commit.

A version that was asked for and that GitHub did not supply is kept: `versions()` lists it under
`unavailable` with the date and reason, and `locate` or `read_file` on it says so.

## Limits

- GitHub only, public repositories only.
- GitHub also serves commits that exist only in a fork of the repository, so a full id is proof of
  the contents, not proof that the commit is on one of that repository's branches. A short id is
  checked against the branches and tags.
- Indexing waits when less than 20 GB of disk is free; `status()` shows the request still queued.

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `REPOSEARCH_HOME` | `~/repoSearch` | the index and `copies/`. Keep it out of `AppData`: a Microsoft Store Python has its writes there redirected |
| `REPOSEARCH_MAX_COPIES_GB` | `20` | limit on the size of `copies/` |
| `REPOSEARCH_HOST` / `REPOSEARCH_PORT` | `127.0.0.1` / `8018` | loopback only |
