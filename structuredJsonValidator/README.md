# structuredJsonValidator

A schema-enforced registry kept in a plain JSON file. The file behaves like a small database:
a strict schema, writes only through named operations, an append-only audit and hash log that
detects out-of-band edits, a query and projection reader, and an optional MCP server (`sjv`).
The core is not tied to any project; the worked example is a registry of Lean declarations,
used only to make the shape concrete.

## Why this exists

Off-the-shelf options each miss one piece:

- lowdb: flat JSON, but no schema at runtime.
- SQLite: real constraints, but a binary file that cannot be grepped or diffed.
- Generic database MCP servers: heavy, and they add a running service and a write-trust surface.

The gap this fills: the published artifact is a plain, diffable file, the schema and integrity
are strictly enforced, and writes go through named operations, so the file cannot drift by
free-form edits.

## Design principles

1. The JSON file is the source of truth and the published artifact.
2. Structure is the same for every entry; only leaf scalars may be `null`.
3. Writes go only through the handler, as verbs, never as raw field edits.
4. Enforcement lives in the library and CLI; the MCP server is a thin wrapper. If the server is
   down, the file and its rules still hold.
5. The reader is a projection engine, so views cannot drift from the source.
6. Integrity comes from an append-only SHA-256 hash log; drift means an out-of-band edit.
7. Writes are atomic (write to a temporary file, then rename).
8. A single writer is assumed.
9. The validator reports every violation and exits non-zero on any.

## Layout

```
core/                     # the project-independent tool
  store.py                # canonical serialization, atomic write, hashing
  schema.py               # structural validation (JSON Schema 2020-12)
  audit.py                # append-only hash log + verify_integrity (drift)
  engine.py               # Registry and Store: operation framework, pre/post validation
  query.py                # get / find (dotted-path filters)
  cli.py                  # argparse CLI over the library
consumers/lean/           # the worked example, kept out of core
  declaration.schema.json # the document schema
  rules.py                # per-disposition rules, id uniqueness, counts
  operations.py           # verbs (rename/move/drop/merge/split/…)
  views.py                # projections (status table, domain table)
consumers/claims/         # the claim-graph collection
  claim.schema.json       # claim node and edge shape
  rules.py                # claim_id uniqueness, status/object/domain enums, edge references
  operations.py           # add/seed/set_status/set_edge/annotate/restate
  views.py                # status table + Mermaid graph (joins claims and declarations)
consumers/deps/           # the declaration dependency graph
  dep.schema.json         # directed edge {id, from, to, kind}; derived data
  rules.py                # id uniqueness (reference integrity is cross-collection)
  operations.py           # import_deps (whole-collection replace) / add_dep
  views.py                # cycles (Tarjan SCC; informational, not a gate)
consumers/store.py        # composition root: build_store + the cross-collection validators
scripts/migrate_to_collections.py  # one-time migration from the single-collection format
mcp_server/               # thin MCP transport (no enforcement)
data/sample.json          # two conforming entries
tests/                    # negative tests showing each rule rejects bad input
```

## Multi-collection store

`core.engine.Store` generalizes the single-collection `Registry` to an envelope of named
collections in one file: `declarations` (the declaration registry), `claims` (a graph of
claims about those declarations), and `deps` (the declaration dependency graph). They share the
same machinery: surrogate ids, operation-mediated writes, one hash chain over the whole store,
`validate` / `verify_integrity` / `export_full`, short receipts, and the configurable
vocabulary. Beyond each collection's own schema and rules, cross-collection validators run after
every write:

- Witness rule: a claim whose status asserts a finished proof (`proved` or `deep`) is valid only
  if some declaration backs it with a complete proof, meaning one marked `sorry_free` (Lean's
  `sorry` is a placeholder for a missing proof). A write that removes the last such declaration
  fails the same check, so a claim cannot outlive its evidence. Other statuses (`conj`, `corr`,
  `commitment`) need no backing declaration.
- Dependency references: every dependency edge's `from` and `to` must resolve to a current
  declaration by its `qualified` name, the same key `reconcile` matches on.

`deps` is derived data: `import_deps` replaces the whole collection on re-extraction, with ids
derived from content, so re-extracting unchanged source is a byte-identical no-op. Migrate a
single-collection registry (or add a new collection to an existing envelope) with
`python -m scripts.migrate_to_collections --data data/registry.json`.

## Where each rule is enforced

- Structural rules (types, enums, required fields, `additionalProperties: false`): the JSON
  Schema in `consumers/lean/declaration.schema.json`.
- Business rules (per-disposition conditionals, id uniqueness, counts): `consumers/lean/rules.py`.
  These go beyond what JSON Schema expresses cleanly.

## CLI

```bash
# structural + business conformance; exit 1 on any violation
python -m core.cli --data data/sample.json validate

# adopt an existing or hand-written file as the managed baseline (records the first hash)
python -m core.cli --data data/sample.json seal

# operation-mediated write (a verb, never a raw edit)
python -m core.cli --data data/sample.json apply rename \
  --json '{"id":"...","new_qualified":"A.B.c","new_file":"A/B.lean","namespace":"A.B","reason":"restructure"}'

# integrity check: run in pre-commit or CI to catch out-of-band edits early
python -m core.cli --data data/sample.json verify-integrity

# reader, projections, audit history
python -m core.cli --data data/sample.json find disposition='"pending"'
python -m core.cli --data data/sample.json view status
python -m core.cli --data data/sample.json history --id '<entry-id>'

# publish the complete validated registry as a deterministic file
python -m core.cli --data data/sample.json export --to ../other-repo/registry/decls.json
```

`seal` writes a sidecar audit log at `data/sample.json.audit.jsonl`; that log is the integrity
anchor and the full mutation history.

Data privacy: by default everything the server or CLI writes under `data/` is treated as private
and git-ignored; only the `sample.json` demo fixture is tracked (see `.gitignore`). To publish a
registry as a committed file, use `export_full` into a consuming repo, point `--data` at a
tracked path outside `data/`, or `git add -f` a specific file. See
[`mcp_server/README.md`](mcp_server/README.md#data-privacy--real-data-is-git-ignored-by-default).

## Publication (`export` / `export_full`)

The working file may live somewhere private; a consuming repo gets a full, validated,
deterministic dump it can commit with normal git. `export` differs from `view`: `view` renders a
lossy projection, while `export` writes the complete
`schema_version` / `anchor` / `counts` / `entries` document.

- Validated: refuses to publish an invalid registry, and refuses a drifted source when sealed.
- Deterministic: entries sorted by `id`, object keys sorted recursively, stable 2-space
  formatting, so git diffs of the output are meaningful. Two exports of the same source are
  byte-identical.
- Traceable: the export is recorded in the audit log (`op: export_full`) with the output's
  `export_sha256`. The record's `resulting_sha256` stays equal to the unchanged source hash, so
  exporting never counts as a source mutation.

The caller only triggers the dump; it never writes registry content directly. What to publish,
where it lives in the consuming repo, and whether it goes through that repo's review gates are
the consuming repo's decisions.

## MCP server (optional)

```bash
SJV_DATA=data/sample.json SJV_PORT=8000 python -m mcp_server.server
# streamable-HTTP MCP at http://127.0.0.1:8000/mcp
```

About 45 tools. Read tools: `get`, `find`, `history`, `view`, `validate`, `check_head`,
`verify_integrity`, the `reconstruct_*` readers and `vocabulary`. Write tools include `seal`, the
declaration verbs, the `claim_*` verbs, `import_deps`, `export_full`, and the generic `apply`
and `apply_store`. The server enforces nothing itself; it calls the library. Grant write access
only to trusted clients. See [`mcp_server/README.md`](mcp_server/README.md) for details.

## Tests

```bash
python -m pytest -q      # structural and business negative tests, engine round-trip, drift detection, export
```

## Adding a second consumer

Add a sibling package under `consumers/` with its own `*.schema.json`, `rules.py` (business
validator), `operations.py` (verbs) and `views.py`, then a `build_registry()` factory. `core/`
needs no changes; it does not depend on the data's shape.

## Design decisions

- Runtime: Python throughout (enforcement core and HTTP MCP server).
- Schema mechanism: JSON Schema 2020-12 (`jsonschema`) for structure, Python for business rules.
  SQLite DDL was rejected because the conditional per-disposition rules are awkward as SQL
  `CHECK` constraints and belong in handler code.
- Audit log: an append-only JSONL sidecar next to the data file.
