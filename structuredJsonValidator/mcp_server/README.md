# sjv MCP server

A thin [FastMCP](https://github.com/modelcontextprotocol) transport over the
`structuredJsonValidator` (`sjv`) enforcement core. It exposes the registry's
read queries and operation-mediated writes as MCP tools over streamable HTTP.

The server enforces nothing itself. Every tool call is delegated to the library
(`consumers.store.build_store(...)`, then the collection's operation), which owns all
schema, business-rule and integrity checks. If the MCP server is down, the file and its
rules still hold. Enforcement failures surface as structured
`{ok: false, error_type, error}` results, never as transport-level crashes.

## Run

```bash
SJV_DATA=data/registry.json python -m mcp_server.server
# streamable-HTTP MCP at http://127.0.0.1:8000/mcp
```

Run it from the `structuredJsonValidator/` folder. A fresh store is built per call, so the
server always reflects the current file on disk.

### Environment variables

| Var        | Default              | Purpose                                        |
| ---------- | -------------------- | ---------------------------------------------- |
| `SJV_DATA` | `data/registry.json` | Path to the JSON registry (the source file).   |
| `SJV_HOST` | `127.0.0.1`          | Bind address. Keep loopback unless you mean it.|
| `SJV_PORT` | `8000`               | Listen port.                                   |
| `SJV_ACTOR`| `mcp`                | Actor name recorded in the audit log.          |
| `SJV_ROOT` | unset                | Source tree `check_head` compares against when no `root` is passed. With neither, `check_head` refuses rather than guessing. |

The audit sidecar is always `<SJV_DATA>.audit.jsonl` (e.g.
`data/registry.json.audit.jsonl`).

## Tools

About 45 tools in all. The main ones are below.

Read (result shapes vary):
- `get(id)` — one entry by id → `{found, entry}`
- `find(filters, count_only?, limit?, offset?, fields?)` — dotted-path AND
  filters → `{count, returned, entries}`. At scale keep the return small:
  `count_only=true` → just `{count}`; `limit`/`offset` page (`count` is always
  the full match total); `fields=[...]` projects only those dotted paths
- `history(id?)` — append-only audit log, optionally per-entry
- `view(kind, count_only?, limit?, offset?)` — render a projection (`status`,
  `domains`, `anomalies`). `anomalies` surfaces entries missing a tag the vocabulary
  requires on one of the ontology axes (the tagging fields, `object`, `domain` and `role` by
  default; see below). It is advisory and never blocks. It is the tagging worklist (large by design): it
  always leads with a summary (total + per-axis missing counts), `count_only`
  returns just that summary, and `limit`/`offset` page the rows (default page 50,
  `limit=0` for all). The paging args are ignored by `status`/`domains`
- `validate()` — full-file conformance → `{valid, violations}`
- `check_head(root?, tier?, limit?)` — does the registry still describe the source tree?
  `tier='paths'` checks every live entry's file exists under `root`; `tier='names'` also
  checks each short name is declared in that file. Also reports duplicate live names and
  tracked source files with no entry. Run it before `export_full`.
- `verify_integrity()` — file hash vs last audit hash → `{ok, hash|error}`
- `vocabulary(name?)` — the shared fleet vocabularies (exit codes, error types, …) as data
- `reconstruct_verdict`, `reconstruct_run_records`, `reconstruct_coverage` — read-only
  helpers for a review workflow that indexes runs with `ingest_reconstruct` and turns them
  into verdictLedger record bodies

Write (each returns `{ok, ...}`; failures return `{ok: false, error_type, error}`):
- `seal()` — adopt the current file as the managed baseline (validate + record hash)
- declaration verbs — `rename`, `move`, `mark_present`, `drop`, `withdraw`, `remove`,
  `merge`, `split`, `reopen`, `add_new`, `annotate`, `link_claim`, `unlink_claim`,
  `add_citation`, `set_verify`
- claim verbs — `claim_add`, `claim_seed`, `claim_set_status`, `claim_set_edge`,
  `claim_drop`, `claim_annotate`, `claim_restate`, `claim_set_vocab`; and `import_deps`
- bulk annotate (scale the tagging pass) — `annotate_many(items)` tags many
  entries by explicit id in one atomic call; `annotate_by_filter(filter, tags,
  dry_run?)` tags every entry matching a `find`-style filter (e.g.
  `{"old.prefix":"ABC"}`, or add `{"ontology.domain":null}` for only-untagged).
  Both reuse the vocab hard-enum, are all-or-nothing, and return a terse receipt;
  `dry_run=true` previews the blast radius (`would_match`, `sample`) without
  writing
- terminal-state guard — `dropped`/`merged`/`split` entries are immutable: a
  disposition-changing verb on one is refused unless `force=true`; use
  `reopen(id, reason)` to return it to `pending` first
- `import_baseline` (reachable only through `apply`) is for founding a registry once. It
  replaces the whole registry, so it refuses a non-empty registry unless `force=true` (so a re-scan cannot wipe all curation). Returns a terse receipt (`touched_count`, not a
  full id echo) for bulk writes; the full list stays in the audit log
- `reconcile(scanner_output, anchor?)` — the safe sibling of `import_baseline`
  for "the source changed": matches scan decls to entries by fully-qualified
  name (identity), updates locations, adds new decls as `pending`, and flags
  vanished / phantom / resurrected names — never silently drops or guesses a
  rename. Returns a terse `{ok, ..., drift}` summary
- `id` is a sjv-minted opaque surrogate (UUID), not a natural key. `file`,
  `qualified`, `line` are plain mutable fields; grep on `qualified`, not `id`.
  Scanner facts carry `qualified` (the match key), never a client `id`
- ontology axes are lists — `object`, `domain`, `role` each store a list of
  vocab values (unset = `[]`); a declaration can be multi-domain. `annotate`
  and the bulk ops coerce a scalar (`"core"` → `["core"]`) and dedupe; `[]`
  clears. Filter untagged entries with `{"ontology.domain": []}`. Per-axis soft
  `cardinality {min,max}` (max `null` = uncapped) drives `view("anomalies")`,
  never validation
- `set_vocab(vocab?)` — adopt the controlled ontology vocabulary from a
  caller-owned config (inline object or path) mapping each ontology field to its
  allowed `values` (+ optional soft `cardinality`). Axes may sit under a `fields`
  key (with metadata siblings, ignored) or as a bare `{field: [values]}` map.
  Omit `vocab` to load the default `tag_vocab.json` from the registry's own data
  folder (next to `SJV_DATA`). That file is private/git-ignored like the
  registry; `data/tag_vocab.sample.json` is the committed template. Once set,
  `validate` rejects ontology values outside their field's list and fields not in
  the vocab. The field set is data — sjv does not hardcode object/domain/role.
  Enforcement is opt-in (no vocab → unconstrained), so ratify values before
  adopting
- `export_full(dest)` — publish the complete validated, deterministic registry
  to `dest` for a consuming repo to commit
- `apply(op, params, collection="declarations")` — generic route to any registered
  operation on a collection; `apply_store(op, params)` does the same for cross-collection
  operations, and `migrate_batch` is also a tool of its own

> Security: the server applies no authentication and no per-tool
> authorization. Any client that can reach the port can write. Bind to
> loopback and grant write access only to vetted clients.

## Data privacy — real data is git-ignored by default

The server writes your live registry to `SJV_DATA` (default
`data/registry.json`) plus its audit sidecar `data/registry.json.audit.jsonl`.
Everything the server writes under `data/` is treated as private and kept out
of git, via `structuredJsonValidator/.gitignore`:

```gitignore
data/*
!data/sample.json
!data/tag_vocab.sample.json
```

Only the demo fixture `data/sample.json` and the vocab template
`data/tag_vocab.sample.json` are tracked. Your real registry, its audit log, and
your live `data/tag_vocab.json` will not be committed.

If you deliberately want to publish a registry as a committed source file,
either:
- point `SJV_DATA` at a path outside `data/` that the consuming repo tracks
  on purpose, or
- use `export_full(dest)` to write a validated, deterministic dump into the
  consuming repo (the recommended publication path), or
- force-add a specific file: `git add -f data/<file>.json`.

## See also

The root [`../README.md`](../README.md) covers the enforcement core, the CLI,
design principles, and the publication (`export` / `export_full`) model.
