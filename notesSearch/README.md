# notesSearch

Read-only full-text search over private notes, served to this host only. SQLite FTS5 from the
Python standard library; no third-party dependency beyond the `mcp` SDK every server here uses.

Built 2026-12-03. The need was measured by the ZeroParadox session: "has this been said before"
sweeps over ~8,200 notes files took three to eight minutes each, and the harness Grep timed out
on the folder. Over the same 8,860 files this answers in about a quarter of a second.

## Guarantees, and where each is enforced

| Guarantee | Enforced by |
|---|---|
| Never writes into an indexed tree | The only source-file access is `open(path, "rb")` and `os.scandir`; there is no write path to switch off. `tests/test_read_only.py` snapshots bytes and mtimes around a full index, and statically checks the module. |
| The index never leaves the host | `Store` refuses an index path inside any indexed root or any git work tree. The default is `%LOCALAPPDATA%\notesSearch\index.sqlite3`. Never `.mcp-local`, which the supervisor pushes to GitHub. |
| Response bodies are not logged | `main()` forces `ZPLOG_ENABLED=0`: the shared call log records bodies into `.mcp-local`. |
| Only this host can connect | The server refuses to start on a non-loopback `NOTESSEARCH_HOST`. |
| Absence is never an empty list | A root that was never indexed, is missing, or errored is a refusal naming it. A stale root or a skipped file answers with `complete: false`. |
| Counts are exact | `total` (paragraphs) and `total_files` are `COUNT`s, independent of `limit`; `truncated` says how many were not returned. |

## Tools

- `search(query, mode, roots, path_glob, limit, offset, group_by_file, fresh)`
- `status()`: per-root state (`indexed`, `stale`, `never_indexed`, `missing`, `error`), last scan
  and last full hash pass (`verified_at`, UTC), file counts, skipped files with reasons.
- `reindex(roots)`: rescan now, hashing every file.

## What was searched, when

Every `search` answer, and `status()`, carries a `searched` block, so a "not located" can say
exactly what it covered:

| Field | Meaning |
|---|---|
| `statement` | Generated sentence: each root's path, include and exclude rules, file count and last full content hash (UTC), any `path_glob`, what was not searched, and the config's declared exclusions. |
| `files_searched` | Files in the searched selection, after `roots` and `path_glob`. |
| `scope_digest` | SHA-256 of the selection rules (each root's name, path, include, exclude, plus `path_glob`). Equal digests mean the same rules. The query and mode are not in it. |
| `content_digest` | SHA-256 over (root, path, sha256) of every searched file. Equal digests mean the same files with the same bytes. A timestamp-only change does not move it. |

The block, the counts and the results come from one database read snapshot, so the statement
describes the exact rows the answer was computed from.

`declared_out_of_scope` (per root, in the config) is prose the config declares about what it
deliberately leaves out. It is served verbatim and labelled as such: the `include` and
`exclude` globs are what actually select files.

## Freshness: files are identified by content

Each indexed file carries the SHA-256 of the exact bytes that were indexed, returned on every
result. Only a changed hash re-indexes a file.

- **Background pass, every `rescan_seconds` (60):** hashes every file. This is the ground
  truth; `verified_at` records it, and a root reads `stale` when it is more than
  `max(3 × rescan_seconds, 300)` seconds old.
- **Each search (`fresh`, default):** hashes only files whose size or timestamp moved, so a note
  saved a moment ago is found without re-reading everything. A timestamp change with unchanged
  content is recorded and not re-indexed.
- **The one gap, and its bound:** an edit that keeps both size and timestamp (a restore, a
  timestamp-preserving copy) is invisible to the per-search check until the next background
  pass, at most one `rescan_seconds` later. `reindex()` closes it immediately.

Measured 2026-12-03 over 8,852 files (88.7 MB): stat walk 0.4 s; read and hash 0.57 s with the
files in the OS cache, 15.4 s cold.

## Disk housekeeping

Every scan commits each root in its own transaction, so indexed data is durable as soon as a
scan finishes. SQLite writes those commits to a side file (`index.sqlite3-wal`) first and folds
them into the main file automatically, but never shrinks the side file: measured 2026-12-03, it
had reached 256 MB beside a 270 MB index. So:

- a `TRUNCATE` checkpoint runs shortly after startup and then every `checkpoint_seconds`
  (default 3600), folding the side file in and cutting it to zero bytes;
- `journal_size_limit` caps the side file at 64 MB between checkpoints;
- a checkpoint blocked by an active reader gives up after 2 s, reports `busy`, and is retried on
  the next rescan rather than an hour later. Nothing is lost either way.

`status()` reports `wal_bytes` and `last_checkpoint` (`never` until the first one runs).

It is a plain SHA-256, deliberately not a git blob id: most notes are uncommitted, and a field
named as a git object would read as "these bytes are in git", which nothing checks.

## Query syntax

Modes `words` (default) and `stem` take FTS5 syntax, case-insensitive:

    four poles                  both words in one paragraph
    "four poles"                exact phrase
    NEAR(bounce epsilon, 10)    within 10 words
    reconstr*                   prefix
    ruling OR rulings, NOT      operators in capitals
    "first-steps"               anything with a hyphen or punctuation must be quoted

`stem` adds Porter stemming (English). `substring` matches the query literally, anywhere: use it
for symbols such as `⊥` and `→`, which the word modes treat as separators. `ε₀` and `ℤ` are
letters and work in every mode.

The unit is a paragraph: a run of non-blank lines, split at 40 lines. Phrase and NEAR match
within one paragraph. Each result has the file path and the line where a query term appears
(`line_located: false` means only the paragraph's first line is known).

## Configuration

Copy `config/roots.sample.json` to `%LOCALAPPDATA%\notesSearch\roots.json` (or set
`NOTESSEARCH_CONFIG`) and set the real paths. The real file stays out of this public repository.
Restart the server after editing. A root whose path changed is re-indexed from scratch.

    python -m notes_server.server          # port 8016 (NOTESSEARCH_PORT)
    mcpSupervisor\mcp.ps1 restart notesSearch

## Tests

    cd notesSearch && python -m pytest -q
