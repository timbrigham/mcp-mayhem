# gitRobot MCP server

Streamable-HTTP FastMCP transport for `core`.

```
$env:GITROBOT_REPO = "C:\path\to\repo"
python -m gitrobot_server.server
# or: scripts\serve.ps1
```

Run it from the `gitRobot/` folder (or after `pip install -e .`), because the shared
`mcpcommon/` package is found by its position in the repository and is not installed. Default
endpoint: `http://127.0.0.1:8010/mcp` (`GITROBOT_HOST`, `GITROBOT_PORT`). At startup the
server checks that `GITROBOT_REPO` is a git repository and exits if it is not. All configuration
is listed in the [gitRobot README](../README.md#configuration).

The server enforces nothing itself. Every tool call is delegated to `core`, which owns tier
classification, gate running, git invocation and the audit log. If the server is down, the rules
still exist and `python -m core.cli` still applies them.

The module path `gitrobot_server` must not be renamed to `mcp_server`. The process supervisor
identifies a running server by process name plus a command-line substring, with no
working-directory or port filter, and `structuredJsonValidator` already runs as
`python -m mcp_server.server`. Sharing the module path would let a gitRobot repair kill that
server.

## Tools

| tool | tier | does |
|---|---|---|
| `read(op, args?, repo_mode?)` | 3 | allow-listed read-only git; anything unclassified is refused |
| `status()` | 3 | tree, branch, unpushed commits, and what would block a push. Large; `read(op='status', args=['--short'])` is the everyday answer. |
| `admission(action?)` | — | the admission set alone: which check types must be green for `action` (default `push`) |
| `requirements(action?)` | — | the admission set plus preconditions, order of operations and why each excluded type is excluded |
| `stage(paths[], repo_mode?, worktree?)` | 2 | named paths only (`-A` refused on the main repo) |
| `unstage(paths[], reason?, repo_mode?, worktree?)` | 2 | removes named paths from the index; the working tree is untouched |
| `commit(message_file, reason?, repo_mode?, worktree?)` | 2 | `pre-commit` pipeline, then commit; message from a file. Still running after 240 s: returns `state: running` and a `run_id` |
| `commit_status(run_id?)` | 2 | `running`, `concluded` (read `decision`), `died` or `none` for one commit, or the latest |
| `preflight(reason?)` | 2 | starts the `pre-push` pipeline without pushing; returns at once |
| `preflight_status()` | 2 | `running`, `passed`, `failed`, `died` or `none` for the current HEAD |
| `push(branch, reason, repo_mode?, commit?)` | 2 | on the main repo, refused unless verdictLedger reports the range satisfies the admission set. Returns a `run_id` at once. `commit` publishes only up to that commit id. |
| `push_status()` | 2 | `none`, `running`, `allowed`, `failed` or `died` for the last push; a `failed` run carries git's transcript |
| `fetch(prune?, reason?, repo_mode?)` | 2 | update remote-tracking refs |
| `switch(branch, create?, reason?)` | 2 | refused while dirty |
| `merge(branch, reason)` | 2 | `--no-ff`; accepts any commit-ish; uncommitted work on untouched paths is carried forward and listed |
| `branch_delete(name, reason)` | 2 | safe delete only |
| `tag_create(name, reason, message_file?)` | 2 | annotated tags; no deletion |
| `remove_files(paths[], reason, cached?, repo_mode?)` | 2 | `git rm` on named paths |
| `worktree(action, ref?, name?)` | 2 | `add`, `list`, `remove`, `prune`, `reap`: the sanctioned isolation path |
| `pull_request(action, reason, …)` | 2 | `open`, `status` or `update_body`, for allow-listed `(head, base)` pairs only |
| `ledger_subjects(observed, ref?)` | 2 | verifies `{path: blob id}` you read against `ref` (default the index) and returns the subjects for a ledger record |
| `attest(run_id, tree)` | 2 | for the project's pre-commit hook: did gitRobot's gate already pass for this exact staged tree in this run? Single use. |
| `explain(refusal_id)` | — | why it was refused and what would satisfy it |
| `history(limit?, full?, op?, decision?)` | — | the append-only operation log; summary rows by default |
| `vocabulary(name?)` | — | the shared vocabularies (exit codes, error types, decisions) as data |

Resources: `docs://gitrobot/readme` (the gitRobot README) and `docs://gitrobot/vocabulary` (the
same vocabularies as `vocabulary()`, rendered from one source).

A refusal sets `isError: true` and returns a JSON body with `ok: false`, `error_type` and
`error`, never a transport crash. A gate refusal also carries `alternative` and `refusal_id`.
Successful calls return `structuredContent` matching each tool's `outputSchema`.

Every tool is `async` and offloads its work to a worker thread. FastMCP runs a synchronous tool
directly on the event loop, so one blocking call would stall the whole server, including the
health endpoint the supervisor polls, and the supervisor would restart it mid-call. A test
asserts every registered tool is a coroutine.

Absent by design, and asserted absent by a test: no `force`, `no_verify`, `skip_gates`,
`allow_dirty` or `repo` parameter, and no raw `passthrough(cmd)`.

## Registration

The supervisor entry (`mcpSupervisor/mcp-servers.json`, created from its sample) and the client
registration must agree on the port, 8010 by default, with
`cmdlineMatch: gitrobot_server.server`. For example, run this from the mediated repository so
the registration applies to that project:

```
claude mcp add --transport http gitRobot http://127.0.0.1:8010/mcp
```

The server name (`gitRobot` here) is what the client's tool names and permission rules are built
from, as `mcp__gitRobot__<tool>`. If you register it under another name, change those rules to
match.

The server is half of a mechanism. The client must also deny the agent direct `git` (for
example a `PreToolUse` hook in the project's Claude Code settings). Without that, an agent keeps
using `git` and never calls these tools.
