# notesSearch

Read-only full-text search over local notes, served to this host only. SQLite FTS5 from the
Python standard library; no third-party dependency beyond the `mcp` SDK every server here uses.

It exists because "has this been said before" searches over several thousand Markdown files took
minutes with plain grep. Over about 8,900 files this answers in about a quarter of a second.

## Quick start

1. Copy `config/roots.sample.json` to `%LOCALAPPDATA%\notesSearch\roots.json` (or set
   `NOTESSEARCH_CONFIG`) and set the real paths. The real file stays out of this public
   repository.
2. Start the server:

       python -m notes_server.server          # port 8016 (NOTESSEARCH_PORT)
       mcpSupervisor\mcp.ps1 restart notesSearch

Restart the server after editing the config. A root whose path changed is re-indexed from
scratch.

## Guarantees, and where each is enforced

| Guarantee | Enforced by |
|---|---|
| Never writes into an indexed tree | The only source-file access is `open(path, "rb")` and `os.scandir`; there is no write path to switch off. `tests/test_read_only.py` snapshots bytes and modification times around a full index, and statically checks the module. |
| The index is kept out of indexed and versioned trees | `Store` refuses an index path inside any indexed root or any git work tree, so the index is not picked up by a later scan or committed by accident. Nothing stops you pointing it at a synced or shared folder. The default is `%LOCALAPPDATA%\notesSearch\index.sqlite3` (override with `NOTESSEARCH_DB`). |
| Response bodies are not logged | `main()` forces `ZPLOG_ENABLED=0`, because the shared HTTP call log records request and response bodies into `.mcp-local`, which is backed up off the machine. |
| Only this host can connect | The server refuses to start on a non-loopback `NOTESSEARCH_HOST`. |
| Absence is never an empty list | A root that was never indexed, is missing, or errored is a refusal naming it. A stale root or a skipped file answers with `complete: false`. |
| Counts are exact | `total` (paragraphs) and `total_files` are `COUNT`s, independent of `limit`; `truncated` says how many were not returned. |

## Tools

- `search(query, mode, roots, path_glob, limit, offset, group_by_file, fresh)`
- `status()`: per-root state (`indexed`, `stale`, `never_indexed`, `missing`, `error`), last scan
  and last full hash pass (`verified_at`, UTC), file counts, skipped files with reasons,
  `wal_bytes` and `last_checkpoint`.
- `reindex(roots)`: rescan now, hashing every file.

## What was searched, and when

Every `search` answer, and `status()`, carries a `searched` block, so "not found" can say exactly
what it covered:

| Field | Meaning |
|---|---|
| `statement` | Generated sentence: each root's path, include and exclude rules, file count and last full content hash (UTC), any `path_glob`, what was not searched, and the config's declared exclusions. |
| `files_searched` | Files in the searched selection, after `roots` and `path_glob`. |
| `scope_digest` | SHA-256 of the selection rules (each root's name, path, include, exclude, plus `path_glob`). Equal digests mean the same rules. The query and mode are not in it. |
| `content_digest` | SHA-256 over (root, path, sha256) of every searched file. Equal digests mean the same files with the same bytes. A timestamp-only change does not move it. |

The block, the counts and the results come from one database read snapshot, so the statement
describes the exact rows the answer was computed from.

`declared_out_of_scope` (per root, in the config) is prose the config declares about what it
deliberately leaves out. It is served verbatim and labelled as such: the `include` and `exclude`
globs are what actually select files.

## Freshness: files are identified by content

Each indexed file carries the SHA-256 of the exact bytes that were indexed, returned on every
result. Only a changed hash re-indexes a file. It is a plain SHA-256, deliberately not a git blob
id: most notes are uncommitted, and a field named as a git object would read as "these bytes are
in git", which nothing checks.

- **Background pass, every `rescan_seconds` (default 60):** hashes every file. This is the
  ground truth; `verified_at` records it, and a root reads `stale` when it is more than
  `max(3 × rescan_seconds, 300)` seconds old.
- **Each search (`fresh`, the default):** hashes only files whose size or modification time
  moved, so a note saved a moment ago is found without re-reading everything. A timestamp change
  with unchanged content is recorded and not re-indexed.
- **The one gap, and its bound:** an edit that keeps both size and modification time (a restore,
  a timestamp-preserving copy) is invisible to the per-search check until the next background
  pass, at most one `rescan_seconds` later. `reindex()` closes it immediately.

For scale: over about 8,850 files (89 MB), the stat walk takes 0.4 s; reading and hashing takes
0.6 s with the files in the OS cache and about 15 s cold.

## Disk housekeeping

Every scan commits each root in its own transaction, so indexed data is durable as soon as a scan
finishes. SQLite writes those commits to a side file (`index.sqlite3-wal`) first and folds them
into the main file automatically, but never shrinks the side file; left alone it reached nearly
the size of the index itself. So:

- a `TRUNCATE` checkpoint runs shortly after startup and then every `checkpoint_seconds`
  (default 3600), folding the side file in and cutting it to zero bytes;
- `journal_size_limit` caps the side file at 64 MB between checkpoints;
- a checkpoint blocked by an active reader gives up after 2 s, reports `busy`, and is retried on
  the next rescan rather than an hour later. Nothing is lost either way.

`status()` reports `wal_bytes` and `last_checkpoint` (`never` until the first one runs).

## Query syntax

Modes `words` (default) and `stem` take FTS5 syntax, case-insensitive:

    retry budget                both words in one paragraph
    "retry budget"              exact phrase
    NEAR(cache eviction, 10)    within 10 words
    reconstr*                   prefix
    timeout OR timeouts, NOT    operators in capitals
    "first-steps"               anything with a hyphen or punctuation must be quoted

`stem` adds Porter stemming (English). `substring` matches the query literally, anywhere: use it
for symbols such as `⊥` and `→`, which the word modes treat as separators. Letters such as `ε₀`
and `ℤ` work in every mode.

The unit is a paragraph: a run of non-blank lines, split at 40 lines. Phrase and NEAR match
within one paragraph. Each result has the file path and the line where a query term appears
(`line_located: false` means only the paragraph's first line is known).

## Configuration

| Setting | Default | Purpose |
|---|---|---|
| `NOTESSEARCH_CONFIG` | `%LOCALAPPDATA%\notesSearch\roots.json` | the roots file |
| `NOTESSEARCH_DB` | `%LOCALAPPDATA%\notesSearch\index.sqlite3` | the index; refused inside an indexed root or a git work tree |
| `NOTESSEARCH_HOST` / `NOTESSEARCH_PORT` | `127.0.0.1` / `8016` | loopback only |
| `rescan_seconds` (roots file) | 60 | background hash pass interval |
| `checkpoint_seconds` (roots file) | 3600 | WAL truncation interval |

Each root has a `name`, a `path`, `include` and `exclude` globs (relative to the root,
`/`-separated, case-insensitive; `**/` crosses folders, and an exclude matching a folder prunes
it), and optional `declared_out_of_scope` prose.

## Tests

    cd notesSearch && python -m pytest -q
