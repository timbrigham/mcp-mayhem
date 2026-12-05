# gitRobot

Mediated git for **one** repository. Destructive operations are refused, mutating
operations are gated and audited, reads pass straight through, and every mutating
call leaves a record — including the refused ones and the clean ones.

```
gitrobot --repo <path-to-repo> status
gitrobot read log -5 --oneline
gitrobot stage src/a.lean docs/b.md
gitrobot commit .msg.txt --reason "fix the valuation bridge"
gitrobot preflight
gitrobot push illustrated --reason "ship the fix"
```

---

## ⚠ This is layer 2 of 3, and it is not sound on its own

gitRobot raises friction against **drift**. It cannot bind an actor who controls
the machine, and it must not be read as if it could.

| layer | what it is | soundness |
|---|---|---|
| 1 | remote branch protection + required status checks | **the only sound layer — ON THE BRANCHES WHERE IT IS ACTUALLY ON** |
| 2 | **gitRobot + a PreToolUse deny on direct `git`** | cooperative; defeats drift, not intent |
| 3 | the installed git hooks | a backstop gitRobot keeps reachable |

> ⛔ **LAYER 1 IS SOUND WHERE IT IS CONFIGURED, AND THAT IS NOT AUTOMATICALLY YOUR BRANCH.**
> Reported by the ZeroParadox consumer 2026-09-08, measured on their side and NOT verifiable
> from gitRobot's read tools: `main` reports `protected: true`, and **`illustrated` — the
> branch every one of their commits actually lands on — reports `protected: false`.** So for
> the branch in daily use, the layer this table calls *the only sound one* is not present, and
> layer 2 is carrying the whole load.
>
> ⚠ The tiering above is unchanged and correct. What was wrong is reading "the only sound
> layer" as a statement about THIS repository rather than about a control that has to be
> switched on per branch. gitRobot cannot see branch-protection settings, so it cannot warn
> you: **checking it is the reader's job, per branch, and this note exists because two
> documents each held half of that and neither could see the other.**

Installing this closes nothing on its own. Layer 2 works because the agent has no
hands, not because the door has a better lock — and an agent that decides to route
around it (a wrapper script, a base64-encoded command, indirection through a
variable) can. That is an accepted limit, not an oversight: the threat model is a
well-intentioned session under pressure treating a block as an obstacle, and
against that, capability removal is the effective control.

**No key, no token, no shared secret.** A local secret is readable by the actor it
defends against. The value here is capability removal and auditability, not
authentication.

## Why *all* of git, not just push

The push gate was the entry point. Pushing is not where the damage happened.

An agent told to "leave the repository exactly as it found it" ran `git reset
--hard` three times on a shared tree, destroyed an uncommitted `CLAUDE.md` edit,
and then correctly reported *"tracked tree clean, HEAD unchanged"* — which was
true, and was the destruction.

**No hook fires on that.** Measured 2026-08-22 on git 2.45.1:

- `git clean -fd` fires **zero** hooks; the file is simply gone.
- `git checkout -- .` fires only *post*-hooks — after the overwrite.
- `git reset --hard` with a hook that exits 1 prints `fatal: ref updates aborted
  by hook`, returns 128, **and the uncommitted work is gone anyway** — the
  worktree clobber happens before the ref transaction the hook guards.

So the most expensive class of incident in this project is invisible to every
hook-shaped mechanism. It has to be refused at the tool surface, which is what
Tier 1 is.

## The three tiers

Split by what an operation can **destroy**, never by mirroring git's command list.

### Tier 1 — refused outright

`reset --hard` (and `--merge`/`--keep`) · `checkout -- <paths>` / `restore` ·
`clean` · `stash` (mutating forms)

Every refusal **names the alternative**: a detached worktree under a scratch area
outside the repository, with its own HEAD, index and working tree. A refusal that
does not say what to do next is how bypasses get invented, so the alternative is a
required field, not a nicety.

> *"Restore the tree"* and *"preserve the tree"* are different instructions and
> only the caller knows which was meant. gitRobot resolves the ambiguity by
> refusing the destructive reading.

### Tier 2 — mediated

| operation | what gitRobot enforces |
|---|---|
| `stage` | named paths only; `-A`/`.`/`-u` refused on the main repo (background agents write here concurrently, and a scratch probe reached permanent history that way). `.claude-local` is exempt — bulk add is its documented flow — reached as a **named mode**, never a path. |
| `commit` | the project's `pre-commit` pipeline runs **first**, so a failing gate costs a report rather than a half-made commit; the installed hook runs again during the commit as the backstop. Message read from a **file**, never argv. |
| `preflight` | STARTS the full `pre-push` pipeline **without pushing** and returns at once; the verdict is recorded against the current HEAD when it lands |
| `preflight_status` | `running` / `passed` / `failed` / **`died`** / `none` for the current HEAD |
| `push` | refuses without a stated reason, and on the main repository unless verdictLedger allows the range being pushed. A passing `preflight` is **not** required; it is an early, non-blocking run of the same pipeline |
| `switch` / `merge` / `rebase` | refused while the tree is dirty. `rebase` additionally refuses to rewrite commits **already on the remote** |
| `branch_delete` | **safe delete only** — an unmerged branch is refused, never force-deleted |
| `tag_create` | annotated tags only; there is deliberately **no tag deletion** |
| `remove_files` | `git rm` on named paths; a file with uncommitted work is refused |
| `fetch` | updates remote-tracking refs; destroys nothing |
| `worktree` | **encouraged** — the sanctioned escape from Tier 1, in one call |

**Why `preflight` is separate from `push`.** A gate that runs *inside* the push has
a zero-length response window: the push completes in the same invocation, so the
findings arrive after the irreversible act. Splitting the verdict from the act is
the point. A preflight is bound to the HEAD it ran against and authorises nothing: it
gives early findings, and the push decision is verdictLedger's, made for the exact range
being pushed.

**Why `preflight` does not wait.** Measured 2026-08-22: the real pipeline took
~155s. ⚠ IT NO LONGER DOES — 2026-09-08 it ran **743s**, and before the consumer's
`env=` fix it hit the 1800s cap at exit 124. The ARGUMENT below is unchanged and got
stronger; the number is a floor, not a current measurement. Held open, that outlives two separate limits — the caller's ~120s call
window, and (the one that actually bit) the supervisor's 30s health poll. FastMCP
runs a synchronous tool function *on the event loop*, so a blocking call stalls
the whole server; the supervisor saw gitRobot unresponsive, declared it Down,
restarted it, and killed the run mid-flight, losing both the verdict and its audit
trail. So every tool is `async` and offloads to a worker thread, and `preflight`
writes a `started` row, runs in the background, and appends the verdict when it
lands. An interrupted run is reported as **`died`** rather than as silence —
because "it failed" and "it never ran" are different facts.

**Why there is no acknowledgement flag.** The spec said these refuse "unless
explicitly acknowledged". No such parameter was built: an acknowledgement flag is
shaped exactly like the `force` / `allow_dirty` parameters that must stay absent,
and that absence is what the whole design rests on. The escape is an action —
commit the work, or take a worktree — and both leave it somewhere a person can
still find it, which an acknowledged switch does not.

**`.claude-local` is a separate repository, and the same verbs reach it.**
`stage` / `commit` / `push` / `fetch` / `remove_files` / `read` all take
`repo_mode='.claude-local'`, which targets that nested repo and its own remote.
Two rules follow from it being genuinely separate: it has **no gate pipeline**, so
`push` there requires no preflight (demanding a verdict from a pipeline that does
not exist would make the operation unreachable, not safe); and its contents must
**never enter the production repo**, so staging a `.claude-local` path in `main`
mode is refused with a pointer to the right mode. The audit records the tree that
was actually touched — logging the main repo's HEAD for a nested write would be a
log that lies.

**gitRobot does not reimplement the gate pipeline.** It invokes the project's own
`tools/verify/hooks.py <phase>`. There was previously one pipeline in shell and
one in Python; they measurably disagreed three ways while checking disjoint
things, and the shell half was retired for it. A third implementation would drift
the same way. What gitRobot adds is that the pipeline cannot be skipped with a
flag, and that its verdict is recorded.

### Tier 3 — read-through

`status` `log` `diff` `show` `ls-files` `ls-remote` `rev-parse` `rev-list`
`cat-file` `describe` `blame` `shortlog`, plus the read forms of
`config` `branch` `remote` `worktree` `stash` `tag`.

No gates, no audit, no confirmation. **An agent that cannot read repository state
is blind, and a blind agent makes worse decisions, not safer ones.** Reads depend
on nothing but a subprocess call — not the gate pipeline, not the preflight, not
network.

**It is an allow-list, and that inversion is deliberate.** An enumerated
deny-list permits every subcommand nobody has thought of yet — this project's most
repeated defect. Here an unclassified operation is refused until someone
classifies it. `branch --list` reads; `branch -D` deletes; splitting by subcommand
alone would have let the second through.

## Absent by design

No `force`, no `no_verify`, no `skip_gates`, no `allow_dirty`, no `repo`, no raw
`passthrough(cmd)`. Their absence is what makes the installed hooks a real
backstop instead of an honour system, so it is **asserted by a test**, not assumed.
*A control nobody has seen fail is a hypothesis.*

Git's own redirect and override flags are refused anywhere they can be passed:
`-C`, `-c`, `--git-dir`, `--work-tree`, `--exec-path`, `--namespace`, `--config-env`.
Each would point git at a different repository or change what runs.

`GITROBOT_REPO` is an allow-list of one, resolved at startup. There is no repo
argument: accepting one would make this a general-purpose git proxy for every
checkout on the machine — a strictly worse hole than the one it closes.

**Where these restrictions are claimed.** They are claimed for the two surfaces an agent
is given: the MCP tools and the `gitrobot` command line. The Python library is the
implementation, not a boundary. Its tool methods (`read`, `stage`, `commit`, …) apply
the same checks, but in-process code can reach git directly (`GitRobot.git`), so
nothing here holds against code running inside the same Python process.

## The audit log

Every Tier 1 and Tier 2 call appends one line to `data/git_ops.jsonl` — timestamp,
actor, operation, arguments, HEAD, branch, tree state, decision, gate verdicts
where run, **which WORKTREE it happened in** (added 2026-09-08 — before that a commit
made in an isolated reviewer worktree and one made in the shared checkout produced
identical receipts), the caller's reason, the refusal's *alternative* (so `explain` survives
a restart), and the writing `pid` (so an interrupted run is detectable). Append-only, same shape as the sibling
registry's audit sidecar.

### Storage backends: `jsonl` and `sqlite`

`GITROBOT_AUDIT_BACKEND` picks where the log lives.

- **`jsonl`** (the default): the file at `GITROBOT_DATA` is the log.
- **`sqlite`**: `<GITROBOT_DATA>.sqlite3` is the log, and the server reads and writes only that
  database. The JSONL file becomes an append-only **mirror** written by a separate process, and
  nothing ever reads it back into the log.

Why it changed (2026-12-04): every status, history and explain call used to parse the whole
log. At 96.6 MB and 65,826 rows, each parse cost about 340 MB and 0.6–1 s, and the server's
private memory had reached 2.7 GB. On SQLite the same lookups take 1–3 ms.

The database stores each line's **exact bytes**, with its sha256 and a hash chain. Triggers
refuse any UPDATE or DELETE. The lookup columns (`op`, `decision`, `head`, `run_id`, and the
refusal id parsed from `detail`) are derived from the line, and `audit-db-verify` recomputes
them. Every answer is still checked against the parsed row, so a wrong column can't produce a
wrong answer. The code is `mcpcommon/sqlitelog.py`.

Each backend refuses the other's state instead of guessing:

- `jsonl` refuses if the database exists, because writing to the file would bypass the log.
- `sqlite` refuses if the database is missing and the JSONL file holds history, because
  starting empty would hide that history.

| command (`python -m core.cli --data <git_ops.jsonl> …`) | what it does |
|---|---|
| `audit-db-import` | Builds `<data>.sqlite3` from the JSONL file. Installs it only if exporting it gives back the source byte for byte. CRLF rows and the one blank line in the live log are preserved. |
| `audit-db-export [--dest F]` | Writes every line to `F` in one atomic replace, each checked against its hash and the chain. |
| `audit-db-mirror [--verify]` | Appends new rows to the mirror. Each run checks the mirror's size and last line; `--verify` also verifies the whole database and compares every mirror line, then prints the sha256 a backup must carry. It refuses, and changes nothing, if the mirror is not an exact prefix of the database. |
| `audit-db-verify` | Checks sequence, hashes, chain, lookup columns and head. Exit 1 on any finding. |
| `audit-db-ack` | **A `#sudo` action.** After a deliberate emergency edit, re-stamps every hash and the head. |

**Rebuilding** the database from the mirror, a backup or an export is `audit-db-import` on that
file. A test (`test_the_database_rebuilds_from_its_own_mirror`) proves the rebuilt database
exports the same bytes, reaches the same chain head, and keeps appending on the same chain.

**Emergency edit:** in ONE transaction, drop `lines_no_update` (or `lines_no_delete`), make the
edit, and recreate the trigger. Then run `audit-db-ack`. Until then, `audit-db-verify` names the
edited rows, and the mirror keeps the original bytes and refuses to continue past them.

**Refusals are logged too, and so are clean passes.** This comes directly from a
measured defect: the consumer project's push gate spends real time and real money
per run and writes no file at all when everything passes, because it only writes
on a finding. Afterwards, *"judged clean"* and *"never ran"* are
indistinguishable — which is precisely the state in which a control has quietly
stopped working.

Tier 3 reads are not logged. They change nothing, and the volume would bury the
signal.

## Architecture

```
gitRobot/
  core/                 engine.py  tiers.py  gates.py  gitio.py  audit.py  errors.py  cli.py
  gitrobot_server/      server.py               # thin FastMCP transport
  data/git_ops.jsonl                            # append-only, gitignored
  scripts/serve.ps1
  tests/
```

`core` owns everything — repo resolution, tier classification, gate running, git
invocation, audit. `gitrobot_server` is transport and enforces nothing. **`core`
is a working library and CLI with no MCP installed**, so if the server is down the
rules still exist and a human can still apply them.

⚠ **The availability trade is real.** Mediating *all* git means a dead gitRobot
leaves agents with no git. That is why it is registered with the supervisor
(health-checked every 30s, automatic repair with backoff) and why Tier 3 must
never depend on anything but a subprocess call.

⚠⚠ **The MCP package is `gitrobot_server/`, not `mcp_server/`, and this is
load-bearing.** The supervisor identifies a running server by process name plus a
command-line substring — no working-directory or port filter. The sibling registry
already runs `python -m mcp_server.server`; a second server on that module path
would be indistinguishable from it, and a gitRobot repair would have targeted and
killed the registry. Never give two supervised servers the same module path.

| env var | default | purpose |
|---|---|---|
| `GITROBOT_REPO` | `C:\Workspace\ZeroParadox` | the one repo this may act on |
| `GITROBOT_DATA` | `data/git_ops.jsonl` | the audit log (`jsonl`), or its mirror (`sqlite`) |
| `GITROBOT_AUDIT_BACKEND` | `jsonl` | `jsonl` or `sqlite`; see *Storage backends* above |
| `GITROBOT_HOST` / `GITROBOT_PORT` | `127.0.0.1` / `8010` | loopback unless you mean otherwise |
| `GITROBOT_ACTOR` | `mcp` | actor recorded in the log |

## Still open — decisions, not omissions

1. **Does `push` run the paid LLM gates?** `preflight` runs whatever
   `tools/verify/hooks.py pre-push` runs; gitRobot does not choose the legs. If
   those legs should be split from the deterministic ones, that split belongs in
   the project's own plan, not here.
2. **`.claude-local`** is lightly mediated (bulk add permitted, no gates). It has a
   private remote and no pipeline. Deliberate, but worth revisiting.
3. **`push` does not reach branch or PR creation**, and `gh` is not proxied.
   Releases mint permanent DOIs; that is a human decision, and it is out of scope
   until someone decides otherwise.
4. **The `.claude-local` → OneDrive backup is superseded.** Pushing `.claude-local`
   to its own private remote is the off-machine path, reachable here via
   `push(branch=…, repo_mode='.claude-local')`.

   > ⛔ **THIS ITEM USED TO SAY A `PostToolUse` HOOK STILL EXISTED AND SHOULD BE REMOVED.
   > IT DOES NOT EXIST.** Searched 2026-09-08 by the consumer and independently here:
   > `PostToolUse` appears **0 times** in ZeroParadox's `.claude/settings.json`, its
   > `settings.local.json`, the user-level `~/.claude/settings.json`, or this repo's
   > local settings. The project carries `PreToolUse` hooks only — four matchers, none
   > of them a backup.
   >
   > ⚠ SCOPE, not a bare absence: settings FILES were searched. A managed or enterprise
   > settings layer is not readable from either side, so this is *not located as of
   > 2026-09-08* rather than *proven absent*.
   >
   > ⭐⭐ THE FINDING IS WHY IT SURVIVED. **Both** this readme and ZeroParadox's
   > `handoff.md` PART 0b asserted the hook existed and was inert — written
   > independently, agreeing, and neither author had opened the file. A hook that was
   > REMOVED and a hook that CANNOT FIRE look identical from every angle except that
   > one. Neither of us had a reason to look, because both readings produce the same
   > true conclusion — *the push is the only backup path now*. **A wrong premise
   > carrying a right conclusion survives indefinitely**, and two documents agreeing
   > is not corroboration when both inherited the belief rather than measured it.

   Nothing remains to remove; there is no ticket.

   One asymmetry worth carrying into that refactor: the mirror was *automatic* on
   every commit, whereas a push is a deliberate act someone has to remember. Same
   coverage, different failure mode — the replacement is only equivalent while the
   push actually happens.

## Tests

```
python -m pytest -q          # 324 tests (2026-09-08; the count moves, re-run it)
```

Every test runs against a disposable repository created per test — never the
configured one. A suite for a guard that could damage the thing it guards would be
its own worst defect. Coverage: a refusal on each Tier 1 operation *with the
uncommitted work asserted still present afterwards*; `-A` refused on the main repo
and permitted for `.claude-local`; a blocked commit and a blocked push on a failing
gate; a clean allow; one audit line per Tier 1/2 call including the clean path; and
the control asserting the absent parameters are still absent.
