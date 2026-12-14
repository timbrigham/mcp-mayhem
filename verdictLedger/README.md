# verdictLedger

An append-only record of check results. Every gate step (a test run, a linter, an AI review, a
human sign-off) emits a validated JSON record saying what it decided, about which exact file
content, and how. The ledger validates each record, serves records back, renders the one-line
human summary, answers whether a commit or push may proceed, computes signal families (counts
of warning patterns over the stream, such as a check that never fires or a verdict later
overturned), and audits git history so that a commit that bypassed the gate is detectable
afterwards.

An invalid or missing record means UNDECIDED, and UNDECIDED blocks. That is the central safety
property: the store can never be the reason something passed.

## Quick start

Python 3.11+. Run it from the `verdictLedger/` folder, as `scripts/serve.ps1` and the
supervisor sample do, or after `pip install -e .`. The code finds the shared `mcpcommon/`
package by its position in this repository, and that package is not part of the install, so the
`zpledger`, `zpledger-mcp` and `signapprove-mcp` entry points work only from an editable install.

```
$env:ZPLEDGER_DATA = "C:\path\to\records.jsonl"     # or pass --data
python -m core.cli status
python -m core.cli genesis <sha>                     # the recording floor
python -m core.cli can-push origin/main..feature --admit unit_tests --admit lint
python -m core.cli crossref
python -m core.cli signals
python -m core.cli evidence-currency --ref HEAD
```

`--data` and `--repo` are top-level options and go before the subcommand; `--repo` defaults to
the current directory. The `db-*` commands need `--data` (or `ZPLEDGER_DATA`). Which check types
must be green is the admission set, which gitRobot owns (`admission(action)` there); the command
line takes it as repeated `--admit` options on `can-push`, and refuses when none is given.

Run the MCP server (streamable HTTP, `127.0.0.1:8011` by default):

```
$env:ZPLEDGER_DATA   = "C:\path\to\records.jsonl"
$env:ZPLEDGER_CONFIG = "C:\path\to\repo\tools\verify"
$env:ZPLEDGER_REPO   = "C:\path\to\repo"
python -m ledger_server.server       # or scripts\serve.ps1
```

`evidence-currency` is the reference implementation of the Evidence Currency measurement: for
each check, the share of the files it covers whose recorded result is for the exact bytes at the
given ref, with stale and never-examined files reported separately. A runnable example is in
[`examples/evidence-currency/`](examples/evidence-currency/README.md).

## A required dependency, by design

When the ledger is down, gated commits and pushes do not land. That is intentional. The remedy
is to start the server, not to add a bypass: a local fallback write would be a second route that
is only used when the first one cannot check anything.

The cost is paid explicitly: the server runs under `mcpSupervisor` (health-checked and
repaired) and listens on loopback with no interactive
authentication.

## One write route

| who | how |
|---|---|
| agents and humans | the MCP tools |
| checkers and hook scripts | an MCP client over loopback HTTP |

`client/record.py` is a reference client: standard library only, no validation logic. It shows
that a stdlib-only client can speak streamable-HTTP MCP (`initialize`,
`notifications/initialized`, `tools/call`, session id from the `Mcp-Session-Id` header, payload
on the SSE `data:` line). Port from it rather than copying it over an existing client: a
project's own client is likely to have grown functions this one does not have.

Because every rule lives in the server, a client cannot drift into a second, weaker copy of
them.

## Record identity uses git's hash

```
id = step@basis#revision          e.g.  unit_tests@b5912c5a223c…#0
```

The key is a composite of things that already exist, not a digest over a description of them.
`basis.value` is a git object id, so git has already content-addressed the thing being judged.
`(step, basis, revision)` is unique in the stream (rule V11), so that triple is the primary key
and everything else is payload. `cost`, `run.started`, `run.id` and `run.config_sha` are fields,
never key parts.

`basis` is the content the check ran against, and it exists at check time:

| basis | value | when |
|---|---|---|
| `tree` | the staged tree id (`git write-tree`) | commit time; the commit object does not exist yet |
| `ref` / `range` | a commit id, or a range | push and tag time |
| `scope` | `<tree id>/<run id>` | many disjoint rounds over one tree (working through a large backlog a slice at a time), each with its own revision slot; the files are the record's subjects. Any other value shape is refused. |
| `subjects` | the git tree id of exactly the signed `{path: blob}` set, mode 100644 (`core.schema.subjects_tree` computes it) | human signatures only (tier `H`, `how: signature`). A signature never competes with an agent record for a tree's revision chain, and re-signing the same bytes lands in the same slot. |

`git write-tree` before a commit equals `rev-parse HEAD^{tree}` after it, so a result is about
content, not time: revert to content that previously passed and the verdict already exists.

`revision` is an ordinal scoped to one `(step, basis)`, so a chain never crosses bases and an
accepted FAIL can never be carried onto content it was not about. Branching is unrepresentable
rather than detected.

A verdict binds `(step, path, git_blob_id)`. It covers exactly the bytes it names, and a FAIL
indicts only the subset it lists in `failing`.

## Validation rules

Each rule makes a known failure unrepresentable.

| rule | refuses |
|---|---|
| V1 | a basis that does not say how it was resolved |
| V2 | a PASS over an empty subject set |
| V3 | claimed agreement that is not unanimous over at least `min_passes` runs |
| V4 | an aggregate referencing records that are not in the stream |
| V5 | an anonymous human signature |
| V6 | a FAIL or UNDECIDED with no reason |
| V7 | unknown top-level keys |
| V8 | a step not registered in `required.v2.json` |
| V9 | a record with no run id |
| V10 | a record whose `run.config_sha` is missing or unknown |
| V11 | a revision that branches or skips |
| V12 | an override with no `who`, or overriding your own decision |
| V13 | a revision past `supersede.max_depth` |
| V15 | a verdict that omits an exemption file its step declares |
| V16 | a mechanical PASS without evidence a run produced, or from an unpinned or unapproved producer |
| V17 | a delegated (AI) verdict that does not name the brief it ran under |
| V18 | a PASS carrying findings above `ordinary` severity |
| V19 | a FAIL that does not name what it indicts (`failing`) |
| V20 | a step whose registry entry declares no producing `module` |
| V21 | a verdict that names no blob, so it could never be shown stale |
| V22 | a step dropping `cost.seconds` after reporting it before, or a malformed cost |
| V23 | a panel verdict whose counts or threshold do not support it |

V14 (deterministic `reason` text) was retired with an earlier content hash; prose is payload.

Every rule has a probe that turns the validator red, plus a neuter control: stub the rules to
return nothing and every probe must go green. A probe that stays red was testing something other
than its rule. `validate(record)` is a dry run that returns every violation and writes nothing.

## Can this push? `can_push`, `inventory`, `progress`

`can_push(rev_range, admission)` walks every commit in the range. The admission set, which says
which check types must be green, belongs to gitRobot (`admission(action)` there), not to the
ledger; omitting it is refused rather than treated as "everything" or "nothing". The policy's
`push.bar` decides how intermediate commits are judged: `tip_green` requires the full bar at the
tip and forgives an intermediate FAIL only when the blobs it indicts are gone at the tip, while
missing and stale results still block at every commit. `every_commit` requires each commit to be
complete.

`inventory(action, ref)` gives full per-step detail for one ref. `progress` answers "what blocks
this, and is it converging" in a few kilobytes; `coverage_gap` and `heal_plan` list what is still
owed and what to re-run; `owed(base, tip)` lists changed bytes no admitted step has judged.

## `crossref`: auditing for a bypass

Walks `rev-list <genesis>..HEAD`, resolves each commit's tree, and asks whether that content was
approved.

| finding | meaning |
|---|---|
| `NOT_RUN` | no step examined this content; it bypassed the gate |
| `INCOMPLETE` | examined, but the required set was short |
| `NOT_APPROVED` | landed over a FAIL or UNDECIDED verdict |

It compares against git history, not against gitRobot's audit log. Both the ledger and that log
are written by the sanctioned path, so a commit made around gitRobot leaves no row in either and
a join between them cannot see it. Git history is the one record a bypass cannot avoid writing
to.

Commits made from a human terminal surface as `NOT_RUN`. That is the audit working, not noise.

The audit is capped at 500 commits by default (`--limit 0` for all), and truncation is reported.

## Configuration files

If changing a policy means editing logic, it is in the wrong place.

- `policy.v1.json`: thresholds, the actions, the lock waits, the push bar, coverage rules.
- `required.v2.json`: the type registry, meaning which steps may record, their scope, and their
  producing module.

They should live in the gated repository (conventionally `tools/verify/`), so a change to the bar
is a reviewable diff in the same history as the work it gates. Resolution order, per file:
`ZPLEDGER_POLICY` / `ZPLEDGER_REQUIRED`, then the directory named by `ZPLEDGER_CONFIG`, then the
ledger's own `config/*.sample.json` as a last resort. A named location that lacks the file is an
error, never a silent fall-through to another copy.

The server builds a fresh ledger on every call, so an edit to either file takes effect on the
next call, with no restart. Treat the files as live the moment they are saved.

`config/loopbreaks.v1.json` is kept in this repository on purpose (override with
`ZPLEDGER_LOOPBREAKS`). A loop break excludes named paths from a step's scope where the step would
otherwise judge its own producer (for example a review step grading its own brief), which
deadlocks: every edit both changes a subject and stales every verdict. Each entry needs a
reason, who decided, and a review date. Because a loop break narrows a gate, the gated project
must not be able to author one.

Required by default: a registered type binds on every action unless an entry says otherwise, and
saying otherwise needs a stated `reason`. A narrowing without a reason is ignored and the type
stays required, so a typo in an exemption fails safe.

A malformed config makes the server serve nothing: every gated action refuses with the config
error. It never falls back to built-in defaults, because a built-in default is a second, weaker
copy of the policy.

## Concurrency

The writer takes a lock with a 30-second bounded wait (`lock.hard_seconds`). Crossing 5 seconds
(`lock.soft_seconds`) stamps an edge-condition observation on the record and still writes. It
never returns "locked": with UNDECIDED blocking, transient contention would become a blocked
commit for nothing.

The 30 seconds matches the supervisor's health-poll interval, and a wait that long is safe only
because every tool is `async` and offloaded to a worker thread, so the health endpoint keeps
answering. A test asserts every registered tool is a coroutine.

One writer process is not one writer thread, and Windows offers no atomic `O_APPEND`, so a torn
line is possible without a lock, and one torn line would make the whole stream unparseable.
Since signApprove (below) also writes, `Store.append` holds an OS lock on `records.jsonl.lock`
across precheck, write and stamp; both waits share the one 30-second bound.

## Storage backends: `jsonl` and `sqlite`

`ZPLEDGER_BACKEND` names the backend; it is never inferred from which files exist.

- `jsonl` (default): `records.jsonl` is the stream and the source of truth.
- `sqlite`: the truth is `records.jsonl.sqlite3` (or `ZPLEDGER_DB`), and `records.jsonl` is a
  side mirror, a reference copy that is never read back. Each distinct subject and subject list
  is stored once, so memory follows distinct content rather than history. On a stream of about
  34,000 records (996 MB of JSONL), the database was 146 MB, and loading everything took 310 MB
  against 3.7 GB for `jsonl`.

Byte identity is enforced. `db-import` refuses any non-canonical line and installs the database
only when its export has the source's exact sha256. Every row keeps the sha256 of its exact line,
and every rebuilt line is checked against it before it is written anywhere.

The mirror is written by the supervisor running `db-mirror` as its own process every minute; no
server writes it. It only grows. If the database stops agreeing with what the mirror already
holds (an emergency edit, a lost row, damage), it refuses and names the first differing line.
Before every backup, `db-mirror --verify` compares every line with its row rebuilt from the
database, and the backup pushes the mirror only if that passes.

    python -m core.cli --data <records.jsonl> db-import          # once; byte-identical or refused
    python -m core.cli --data <records.jsonl> db-mirror [--verify]
    python -m core.cli --data <records.jsonl> db-export --dest X # a fresh full copy, verified
    python -m core.cli --data <records.jsonl> db-verify          # structural check, exit 1 on a problem

A wrong mix refuses rather than guesses: `jsonl` with a database present (the file may be a stale
export), or `sqlite` with no database beside a non-empty `records.jsonl`.

Emergency edits are possible and never silent. Triggers refuse UPDATE and DELETE of content from
every connection, as a guard rail against accidents rather than a lock. To edit: stop
verdictLedger and signApprove, `DROP TRIGGER records_no_content_update`, edit the row (`body` is
canonical JSON text; subjects live in `atoms`/`sets`, shared between records), and recreate the
trigger (its text is in `core/sqlstore.py` `SCHEMA`). `verify_integrity` then reports `MODIFIED`
and names the rows, and the breach stays reported until a person runs
`python -m core.cli integrity-ack --who <name> --reason <why>`. That command is deliberately
CLI-only, so an agent calling the server cannot clear its own alarm.

## Human records are queued, and written only on approval

`who` is never verified, so a `signature` or `override` written straight to the ledger would be
indistinguishable from one an agent wrote in a person's name. So `sign`, `override` and any
`append` with one of those `how` values refuse on the main server (:8011). The route:

    queue_sign / queue_override   :8011. Dry-runs the record (refuses if the validator would)
                                  and queues the fields plus a sha256. Writes no record.
    pending_signatures            :8011. Every queued entry, every field.
    withdraw_signature            :8011. The entry can never be approved.
    approve_signature             signApprove :8015 only. Restates every field, refuses any
                                  difference, and writes the record once, with run.id
                                  `signapprove-<queue id>` and run.env naming the queue id and
                                  payload hash.

signApprove is the only process that opens `Ledger(human_route=True)`, and a test scans for any
other call. What makes approval hold is outside this repository: register signApprove
(`--scope local`) only in the project the approving human works from, with an `ask` permission
rule on `mcp__signApprove__approve_signature`, so every call prompts the human with the full
record. Run it with the same `ZPLEDGER_*` environment as the main server so both read one stream,
one config and one queue. `genesis` is unaffected: it is the ledger's own floor marker, not a
person's signature.

## Absent by design

No `delete`, `edit`, `update`, `force`, `skip_validation`, `set_verdict`, bulk import, or raw
`passthrough`, asserted by a test over the tool registry. A wide FAIL is corrected with
`narrow(record_id, failing)`, which appends a narrower record rather than editing one.

## Layout

```
verdictLedger/
  core/                schema  config  validate  store  sqlstore  ledger  inventory  canpush
                       crossref  signals  signqueue  render  cli
  ledger_server/       server.py, inputs.py, results.py   # thin FastMCP transport, :8011
  signapprove_server/  server.py                          # :8015, approve_signature only
  config/              policy.v1.sample.json  required.v2.sample.json  loopbreaks.v1.json
  client/              record.py                          # reference client
  data/                records.jsonl                      # append-only, gitignored
  examples/            evidence-currency/
```

The MCP package is `ledger_server`, never `mcp_server` (structuredJsonValidator) or
`gitrobot_server` (gitRobot). The supervisor matches processes by name plus a command-line
substring, and a repair force-kills every match on the machine, so a shared module path would let
one server's repair kill another.

| env var | default | purpose |
|---|---|---|
| `ZPLEDGER_DATA` | `data/records.jsonl` | the stream (or its mirror under `sqlite`) |
| `ZPLEDGER_CONFIG` | unset | directory holding `policy.v1.json` and `required.v2.json` |
| `ZPLEDGER_POLICY` / `ZPLEDGER_REQUIRED` | unset | per-file overrides |
| `ZPLEDGER_LOOPBREAKS` | `config/loopbreaks.v1.json` | the loop-break register |
| `ZPLEDGER_REPO` | none usable for the server; current directory for the CLI | the git repository whose content is judged |
| `ZPLEDGER_BACKEND` / `ZPLEDGER_DB` | `jsonl` / `<data>.sqlite3` | storage backend |
| `ZPLEDGER_SIGNQUEUE` | `signqueue/` beside the stream | the human-record queue |
| `ZPLEDGER_HOST` / `ZPLEDGER_PORT` | `127.0.0.1` / `8011` | main server |
| `SIGNAPPROVE_HOST` / `SIGNAPPROVE_PORT` | `127.0.0.1` / `8015` | signApprove |
| `ZPLEDGER_ACTOR` | `mcp` for the server and the sign queue; `operator` as the `who` of a `genesis` record | actor recorded on writes |
| `ZPLEDGER_RUN` | unset | the pipeline's run id, exported per invocation |
| `ZPLEDGER_URL` / `ZPLEDGER_TIMEOUT` | `http://127.0.0.1:8011/mcp` / `45` | used by `client/record.py` |

Always set `ZPLEDGER_REPO` for the server; its built-in default is the author's own checkout.

## Status and known limits

Built and running: the fail-closed config loader, schema and identity, V1 to V23 (V14 retired)
with probes, the append-only store with the bounded-wait lock, both storage backends, genesis,
the human-record queue and signApprove, `validate`, `get`, `find`, `render`, `requirements`,
`policy`, `inventory`, `progress`, `coverage`, `coverage_gap`, `heal_plan`, `can_push`, `owed`,
`crossref`, `evidence-currency`, the CLI, the MCP server and the reference client.

Signal families computed today: coverage gap, never fired, repeat subject, basis drift, edge
condition, unmeasured cost, overturn. Not yet built: flake, disagreement, escalation,
time-to-clear, suppression growth, first-failure latency.

Limits:

- `who` on a record is not authenticated; the human-record queue and the `ask` rule are what
  make a signature attributable.
- The config files are read from disk on every call, so an uncommitted edit to them changes the
  bar for every caller immediately, including a push already being evaluated.
- `crossref` reports what landed without a verdict; it does not prevent it. Prevention is
  gitRobot's job and branch protection's.

## Tests

```
python -m pytest -q          # about 30 seconds
```
