# gitRobot

A git front end for AI coding agents, bound to one repository. Operations that can destroy
work are refused, operations that change the repository are gated and audited, and reads pass
straight through. Every mutating call leaves an audit record, including refusals and clean
passes.

It is an MCP server (`gitrobot_server/`) over a library and command line (`core/`). The rules
live in `core`, so they still apply from the command line when the server is down.

## Quick start

Python 3.11+. Run it from the `gitRobot/` folder, as `scripts/serve.ps1` and the supervisor
sample do, or after `pip install -e .`. The code finds the shared `mcpcommon/` package by its
position in this repository, and that package is not part of the install, so a non-editable
install of `pyproject.toml`'s `gitrobot` and `gitrobot-mcp` entry points will not run.

Set the repository first. The built-in default is the author's own checkout and will not exist
on your machine:

```
$env:GITROBOT_REPO = "C:\path\to\repo"      # or pass --repo before the subcommand
python -m core.cli read log -5 --oneline
python -m core.cli stage src/app.py docs/notes.md
python -m core.cli commit .msg.txt --reason "fix the parser"
python -m core.cli preflight
python -m core.cli push feature --reason "ship the parser fix"
```

`commit` and `preflight` run the target repository's `tools/verify/hooks.py`: without it,
`commit` refuses and commits nothing, and `preflight` reports a failed run. `preflight` and
`status` also ask verdictLedger, and wait on it if it is slow to answer. `push` on the main
repository needs a reachable verdictLedger and a non-empty admission set for `push` (see
below). Reads, `stage` and `worktree` need neither.

Global options (`--repo`, `--data`, `--actor`, `--repo-mode`) go before the subcommand.

Run the MCP server:

```
$env:GITROBOT_REPO = "C:\path\to\repo"
python -m gitrobot_server.server        # or scripts\serve.ps1
```

It serves streamable HTTP on `127.0.0.1:8010` by default. See
[`gitrobot_server/README.md`](gitrobot_server/README.md) for the tool list and registration.

The command line covers `read`, `status`, `stage`, `commit`, `preflight`, `push`, `fetch`,
`switch`, `merge`, `branch-delete`, `tag-create`, `remove-files`, `worktree`,
`explain`, `history` and the `audit-db-*` commands. These are MCP only: `unstage`,
`pull_request`, `ledger_subjects`, `attest`, `admission`, `requirements`, `commit_status`,
`preflight_status`, `push_status` and `vocabulary`. Exit codes: 0 success, 1 refusal or gate or git failure,
2 usage error.

## Where it sits: one layer of three

gitRobot adds friction against an agent that drifts. It cannot bind an actor who controls the
machine.

| layer | what it is | strength |
|---|---|---|
| 1 | remote branch protection and required status checks | the only layer that holds against a determined actor, and only on branches where it is enabled |
| 2 | gitRobot, plus a client-side rule that denies the agent direct `git` | cooperative; stops drift, not intent |
| 3 | the repository's installed git hooks | a backstop gitRobot always leaves in the path |

Branch protection is configured per branch, and gitRobot cannot see it. Check it yourself for
each branch the agent actually pushes to; on an unprotected branch, layer 2 carries the whole
load.

Installing gitRobot closes nothing on its own. It works because the agent is denied direct
`git` and is given these tools instead. An agent that sets out to route around it (a wrapper
script, an encoded command, indirection through a variable) can. That is an accepted limit:
the threat model is a well-intentioned agent under pressure treating a block as an obstacle,
and against that, removing the capability is the effective control.

There is no key, token or shared secret. A local secret is readable by the actor it would
defend against, so the value here is capability removal and auditability, not authentication.

## Why it mediates all of git, not just push

The costly failures were not pushes. An agent asked to leave a repository as it found it ran
`git reset --hard`, destroyed uncommitted work, and then accurately reported the tree clean.
No git hook can prevent that (checked on git 2.45.1):

- `git clean -fd` fires no hooks at all.
- `git checkout -- .` fires only post-hooks, after the files are overwritten.
- `git reset --hard` with a hook that exits 1 returns 128 with `fatal: ref updates aborted by
  hook`, and the uncommitted work is gone anyway: the working tree is overwritten before the
  ref update the hook guards.

So these operations have to be refused at the tool surface.

## The three tiers

Operations are grouped by what they can destroy, not by git's command list.

### Tier 1: refused

`reset --hard` (and `--merge` / `--keep`), `checkout -- <paths>`, `restore`, `clean`, and the
mutating forms of `stash`.

Every refusal names the alternative: a private detached worktree under a scratch folder
outside the repository (`%TEMP%\gitrobot-worktrees`), with its own HEAD, index and working
tree. The alternative is a required part of every refusal, because a refusal that does not say
what to do next invites a workaround. Each refusal also carries a `refusal_id`; `explain` returns
the long form.

### Tier 2: mediated

| operation | what gitRobot enforces |
|---|---|
| `stage` | named paths only. `-A`, `.` and `-u` are refused on the main repository, because other agents may be writing to the same checkout and a bulk add stages their files too. |
| `unstage` | named paths only; removes index entries and never touches the working tree |
| `commit` | the project's `pre-commit` pipeline runs first, so a failing gate costs a report rather than a half-made commit; the installed hook runs again during the commit. The message is read from a file, never from an argument. `worktree=<path>` commits from a registered worktree, and the gate runs in that tree. A commit still running after 240 s returns a `run_id` and carries on; a second commit in the same tree is refused until it ends. |
| `commit_status` | `running`, `concluded`, `died` or `none` for one commit by `run_id`, or for the latest. `concluded` carries the decision and the gate's output. |
| `preflight` | starts the full `pre-push` pipeline without pushing and returns at once; the result is bound to the HEAD it ran against |
| `preflight_status` | `running`, `passed`, `failed`, `died` or `none` for the current HEAD |
| `push` | requires a stated reason. On the main repository it also requires verdictLedger to report the commit range being pushed as satisfying the admission set (below). A passing `preflight` is not required and is not consulted. Runs in the background; `push_status` reports the outcome. |
| `switch` | refused while the tree is dirty |
| `merge` | `--no-ff`, reason required, gated like a commit. A dirty tree does not block it: uncommitted work on paths the merge does not touch is carried forward and listed in the receipt. |
| `branch_delete` | safe delete only; an unmerged branch is refused, never force-deleted |
| `tag_create` | annotated tags only. There is no tag deletion. |
| `remove_files` | `git rm` on named paths; a path with uncommitted changes is refused unless `cached` |
| `fetch` | updates remote-tracking refs; destroys nothing |
| `worktree` | `add`, `list`, `remove`, `prune`, `reap`. The sanctioned alternative to every Tier 1 operation. |
| `pull_request` | open a GitHub pull request, read its status, or update the body of one gitRobot opened. Only for `(head, base)` pairs listed in `config/pull_requests.v1.json`, through `gh`. No merge, approve or close. The shipped file allows a single pair from the author's setup; replace it with yours. |
| `ledger_subjects` | verifies the git blob ids a checker says it read against the index (or another ref), for recording a verdict |
| `attest` | lets the project's pre-commit hook ask whether gitRobot's own gate already passed for exactly this staged tree in this run; single use |

**Why `preflight` is separate from `push`.** A gate that runs inside the push reports after the
push has happened. Running the same pipeline beforehand gives findings while they can still be
acted on. The push decision itself belongs to verdictLedger, evaluated for the exact range being
pushed.

**Why `preflight` and `push` return immediately.** The pre-push pipeline can run for many
minutes (up to the 1800 s cap), which outlives both an MCP client's call window and the
supervisor's 30-second health poll. FastMCP runs a synchronous tool on the event loop, so one
blocking call stalls the whole server, and the supervisor would restart it mid-run. Every tool
is therefore `async` and offloads to a worker thread; `preflight` and `push` write a `started`
row, run in the background, and record their outcome when it lands. An interrupted run is
reported as `died`, because "it failed" and "it never ran" are different facts. A `died` push
may still have reached the remote, so check `read(op='ls-remote')` before retrying. This
applies to the MCP tools; the command line waits for the result by default
(`preflight --no-wait` returns at once, but the run happens in a background thread of the
command-line process and stops when that process exits, so from the command line use the
waiting form).

**Why there is no acknowledgement flag.** An "I acknowledge" parameter has the same shape as the
`force` and `allow_dirty` parameters that must stay absent. The way past a dirty-tree refusal is
an action, committing the work or taking a worktree, and both leave the work somewhere a person
can find it.

**gitRobot does not reimplement the gate pipeline.** It runs the project's own
`tools/verify/hooks.py pre-commit` or `pre-push` in the target repository (timeouts 300 s and
1800 s). If that entry point is missing, gitRobot refuses rather than skipping the gate. What it
adds is that the pipeline cannot be skipped with a flag and that its outcome is recorded. The
hook receives `GITROBOT_OP` and `GITROBOT_RUN_ID` (and `GITROBOT_ADMITTED`) as provenance; they
are informational, not evidence.

**The admission set.** `config/admission.v1.json` lists, per action (`commit`, `push`, `tag`),
which registered verdictLedger check types must be green. verdictLedger owns what may be
recorded and how completeness is computed; gitRobot owns only which types gate which action, so
lowering the bar takes edits in two systems. An absent or unreadable file refuses, its
`default` must be `NOT_ADMITTING`, and an empty list for an action refuses that action on the
main repository. The shipped file names the author's own check types; replace them with yours.

**An optional nested repository.** `stage`, `unstage`, `commit`, `push`, `fetch`,
`remove_files` and `read` accept `repo_mode='.claude-local'`, which targets a separate git
repository at `.claude-local/` inside the target repository (for agent working notes) and its
own remote. It is a named mode, never a path. Bulk staging is allowed there, and it has no gate
pipeline, so `push` there needs no ledger verdict; the reason and the audit row still apply.
Staging a `.claude-local` path in `main` mode is refused with a pointer to the right mode. The
audit records the repository that was actually touched.

**Worktree reaping.** The server sweeps abandoned worktrees hourly: clean ones after 48 hours,
dirty ones after 7 days (`config/worktree_reaper.v1.json`). Commits survive, since a
worktree's objects live in the shared store; only uncommitted state is at risk. The main
checkout is never reaped.

### Tier 3: read-through

`status`, `log`, `diff`, `show`, `ls-files`, `ls-remote`, `rev-parse`, `rev-list`, `cat-file`,
`describe`, `blame`, `shortlog`, `grep`, plus the read forms of `config`, `branch`, `remote`,
`worktree`, `stash` and `tag`.

No gates, no audit, no confirmation. An agent that cannot read repository state makes worse
decisions, not safer ones, so reads depend on nothing but a subprocess call: not the gate
pipeline, not the ledger, not the network.

This is an allow-list. An operation nobody has classified is refused until someone classifies
it, and classification goes down to the flag: `branch --list` reads, `branch -D` deletes.

## Absent by design

There is no `force`, `no_verify`, `skip_gates`, `allow_dirty` or `repo` parameter, and no raw
`passthrough(cmd)`. A test asserts they stay absent; their absence is what makes the installed
hooks a real backstop.

Git's redirect and override options are refused wherever they could be passed: `-C`, `-c`,
`--git-dir`, `--work-tree`, `--exec-path`, `--namespace`, `--config-env`,
`--no-replace-objects`. So are `--no-verify`, `-n`, `--force`, `-f` and `--force-with-lease`.
A few reads are exempt where git uses the same token harmlessly: `log -n`, `grep -n`, `tag -n`,
and `rev-parse --git-dir`, which only prints the path.

A push branch name starting with `-` or `+`, containing `:`, or under `private/` is refused,
and the name must be an existing local branch, because refspec syntax can express a force push.

`push(branch, commit=<id>)` publishes the branch only up to that commit. `commit` takes a commit
id and nothing else. The commit must already be on the local branch and not yet on the remote,
the ledger is asked about the range ending at that commit, and the push is never forced. The
pre-push hook runs as usual, but any check in it that reads `HEAD` or the working tree sees the
later commits too.

The repository is fixed at startup by `GITROBOT_REPO`. There is no repository argument:
accepting one would turn this into a git proxy for every checkout on the machine.

These restrictions are claimed for the two surfaces an agent is given: the MCP tools and the
command line. The Python library is the implementation, not a boundary; in-process code can
reach git directly (`GitRobot.git`).

## The audit log

Every Tier 1 and Tier 2 call appends one record: timestamp, actor, operation, arguments, HEAD,
branch, tree state, worktree, decision, gate results where run, the caller's reason, a refused
call's alternative (so `explain` works after a restart), and the writing process id (so an
interrupted run is detectable). It is append-only.

Clean passes are logged as well as refusals. A gate that writes only on a finding leaves
"judged clean" and "never ran" indistinguishable afterwards, which is exactly the state in
which a control can stop working unnoticed.

Tier 3 reads are not logged.

### Storage backends: `jsonl` and `sqlite`

`GITROBOT_AUDIT_BACKEND` selects where the log lives.

- `jsonl` (default): the file at `GITROBOT_DATA` is the log.
- `sqlite`: `<GITROBOT_DATA>.sqlite3` is the log, and the server reads and writes only the
  database. The JSONL file becomes an append-only mirror written by a separate process
  (`audit-db-mirror`), and it is never read back into the log.

SQLite exists for scale: on a log of about 66,000 rows (97 MB), each status, history or explain
call that parsed the whole JSONL file took 0.6 to 1 s and about 340 MB of memory; the same
lookups on SQLite take 1 to 3 ms.

The database stores each line's exact bytes with its sha256 and a hash chain, and triggers
refuse UPDATE and DELETE. The lookup columns (`op`, `decision`, `head`, `run_id` and the
refusal id) are derived from each line and recomputed by `audit-db-verify`, and every answer is
checked against the parsed row. The implementation is `mcpcommon/sqlitelog.py`.

Each backend refuses the other's state rather than guessing: `jsonl` refuses if the database
exists, and `sqlite` refuses if the database is missing while the JSONL file holds history.

| command (`python -m core.cli --data <git_ops.jsonl> …`) | what it does |
|---|---|
| `audit-db-import` | builds `<data>.sqlite3` from the JSONL file, and installs it only if exporting it reproduces the source byte for byte |
| `audit-db-export [--dest F]` | writes every line to `F` in one atomic replace, each checked against its hash and the chain |
| `audit-db-mirror [--dest F] [--verify]` | appends new rows to the mirror. `--verify` also verifies the whole database, compares every mirror line, and prints the sha256 a backup must carry. Refuses, changing nothing, if the mirror is not an exact prefix of the database. |
| `audit-db-verify` | checks sequence, hashes, chain, lookup columns and head; exit 1 on any finding |
| `audit-db-ack` | after a deliberate emergency edit, re-stamps every hash and the head. The command itself checks nothing and asks for no approval; as a matter of policy, run it only with the repository owner's explicit approval for that edit. |

To rebuild the database from the mirror, a backup or an export, run `audit-db-import` on that
file. A test proves the rebuilt database exports the same bytes, reaches the same chain head and
keeps appending on the same chain.

Emergency edit: in one transaction, drop `lines_no_update` (or `lines_no_delete`), make the
edit, and recreate the trigger; then run `audit-db-ack`. Until then, `audit-db-verify` names the
edited rows, and the mirror keeps the original bytes and refuses to continue past them.

## Configuration

| env var | default | purpose |
|---|---|---|
| `GITROBOT_REPO` | none usable (see below) | the one repository this may act on |
| `GITROBOT_DATA` | `data/git_ops.jsonl` | the audit log (`jsonl`), or its mirror (`sqlite`) |
| `GITROBOT_AUDIT_BACKEND` | `jsonl` | `jsonl` or `sqlite` |
| `GITROBOT_HOST` / `GITROBOT_PORT` | `127.0.0.1` / `8010` | server bind address |
| `GITROBOT_ACTOR` | `mcp` (server), `cli` (command line) | actor recorded in the log |
| `GITROBOT_LEDGER_URL` | `http://127.0.0.1:8011/mcp` | verdictLedger, consulted by `push` |
| `GITROBOT_LEDGER_TIMEOUT` | `60` | seconds per ledger request |
| `GITROBOT_ADMISSION` | `config/admission.v1.json` | the admission set |

Always set `GITROBOT_REPO` (or pass `--repo`). The built-in default is the author's own checkout
and will not exist on your machine; the server checks the repository at startup and fails
immediately if it is missing.

If verdictLedger is unreachable, `push` on the main repository is refused with error type
`ledger_unreachable`. There is no fallback route.

## Architecture

```
gitRobot/
  core/             engine  tiers  gates  gitio  audit  ledger  errors  cli
  gitrobot_server/  server.py, results.py      # thin FastMCP transport
  config/           admission.v1.json  pull_requests.v1.json  worktree_reaper.v1.json
  data/             git_ops.jsonl               # gitignored
  scripts/serve.ps1
  tests/
```

`core` owns repository resolution, tier classification, gate running, git invocation and the
audit log. `gitrobot_server` is transport only.

Mediating all of git means that if gitRobot is down, agents have no git. That is why it runs
under `mcpSupervisor` (health-checked every 30 s, repaired with backoff) and why Tier 3 depends
on nothing but a subprocess call.

The MCP package is named `gitrobot_server`, not `mcp_server`. The supervisor finds a server's
process by name plus a command-line substring, and a repair kills every match on the machine;
`structuredJsonValidator` already runs as `mcp_server.server`, so a shared module path would let
one server's repair kill the other.

Both `gitRobot` and `verdictLedger` ship a top-level package named `core`, so an editable
install of each needs its own environment; running each from its own folder, as
`scripts/serve.ps1` does, avoids the clash.

## Known limits

- It defeats drift, not intent: an agent determined to reach git another way can.
- It cannot see branch protection; check layer 1 per branch yourself.
- `.claude-local` is lightly mediated: bulk add is allowed and there is no gate pipeline.
- `gh` is not proxied beyond `pull_request`, and there is no merge, approve, close or release
  operation. Those stay with a human.
- Whether the pre-push pipeline makes paid model calls is decided by the project's own
  `tools/verify/hooks.py`, not by gitRobot.
- A worktree does not carry gitignored or nested content from the main checkout. A checker that
  enumerates files can see fewer of them there and still exit 0, and gitRobot cannot detect
  that. Compare subject counts with the main checkout.

## Tests

```
python -m pytest -q          # about 2.5 minutes
```

Every test runs against a disposable repository created for that test, never the configured
one. The suite covers a refusal on each Tier 1 operation with the uncommitted work asserted
still present afterwards; bulk staging refused on the main repository and allowed for
`.claude-local`; a commit and a push blocked by a failing gate; a clean allow; one audit record
per Tier 1 and Tier 2 call, including clean passes; and the absent parameters staying absent.
