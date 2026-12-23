# mcpSupervisor

A keep-alive watchdog for local MCP servers on Windows. One scheduled task polls every
server listed in a manifest, and repairs anything that has stopped responding.

It is a general-purpose supervisor that happens to live here. Every entry in the sample is one
of this repo's own servers, but it is not limited to them; see "Adding your own servers" below.

## Setup

The manifest is machine-specific and deliberately untracked. Create yours from the sample:

    Copy-Item .\mcp-servers.sample.json .\mcp-servers.json

The sample ships entries for this repo's servers (`sjv` on 8000, `gitRobot` on 8010,
`verdictLedger` on 8011, and the others on 8012 to 8017). Edit it for your machine, then
register the scheduled task:

    .\mcp.ps1 install

This needs elevation; the script self-elevates via UAC, so approve the prompt. It registers
a single `MCP-Supervisor` task that runs at logon as the logged-on user, so the servers it
launches inherit your user-scope environment variables.

## Commands

    .\mcp.ps1 status              # table: name, port, health, listener pid, uptime,
                                  # then the age of the last backup that reached the remote
    .\mcp.ps1 start   <name>      # also: stop, restart
    .\mcp.ps1 logs    <name>      # tail that server's stdout/stderr
    .\mcp.ps1 once                # one supervision pass, then exit
    .\mcp.ps1 install             # register/refresh the scheduled task (UAC)
    .\mcp.ps1 uninstall
    .\mcp.ps1 reconcile-tasks     # list legacy per-server tasks; -Force removes them

`<name>` is optional throughout - omit it to act on every server in the manifest.

## The ${McpRoot} token

Any `exe`, `args`, `workingDir`, or `env` value in the manifest may contain `${McpRoot}`,
which expands to the folder holding the manifest, with `..` segments collapsed. Use it so
the manifest stays portable instead of hardcoding an absolute location:

    "workingDir": "${McpRoot}\\..\\structuredJsonValidator"

Values without the token pass through untouched.

## Adding your own servers

Any local MCP server that listens on an HTTP port can be supervised. Add an entry with:

- `kind: "process"` if the server binds the port itself.
- `kind: "proxyWithChild"` if it is a stdio server fronted by a proxy such as `mcp_proxy`.
  The proxy keeps holding the port even when its backend has died, so
  `identity.requireChildProcess` names the child that must also be alive for the server to
  count as healthy.

Two constraints are load-bearing:

- **`identity.cmdlineMatch` must be unique across servers.** Process lookup matches on
  process name plus a command-line substring only - no working directory, no port - and a
  repair force-kills every machine-wide match. Two servers sharing a module path would be
  indistinguishable, and repairing one would kill the other.
- **Ports must match** the URL registered for that server in `~/.claude.json`.

Secrets are never stored in the manifest. List the variable *names* a server needs in
`requiredEnv`; the supervisor refuses to launch it until those user-scope variables are
set, rather than starting a broken process.

## Health checks

Layered, in order: is anything listening on the port; for `proxyWithChild`, is the required
child process alive; then an HTTP GET with a 5-second timeout. Any HTTP status counts as alive,
including 4xx: MCP endpoints commonly return 406 to a bare GET. A connection failure or a
timeout counts as a miss.

A server that is still listening but misses the probe is treated as busy, not dead: the poll
loop restarts it only after `httpMissesBeforeRestart` consecutive misses (manifest top level,
default 3). If nothing is listening on the port at all, it is restarted on the first poll.
`mcp.ps1 start` restarts on the first miss.

## Backups

The supervisor also backs up a git repository of run data, by default and with no manifest
keys needed. Every `backupMinutes` (manifest
top level, default 30) it commits and pushes the repository at `backupRepo` (default
`..\.mcp-local` beside this folder; `${McpRoot}` is allowed). Backups and side jobs run in a
separate process (`Maintain-Mcp.ps1`), one pass at a time, so a slow one never delays a health
check; a pass that runs longer than 10 minutes is logged. Every outcome, including failures, is written to `last-backup.json` in that
repository.

Per server, two optional jobs run the server's own command as a separate process:

- `backupExport` (`{"args": [...]}`) runs before every backup. It must print `sha256` and
  `dest`, and the backup commits only if the file to be committed carries that hash. If an
  export fails, nothing is committed.
- `sideJob` (`{"args": [...], "everyTicks": N}`) runs every N polls, for routine work such as
  appending to a mirror file.

Oversized files are committed in parts rather than whole. `status` reports how long ago a backup
last reached the remote, in red if it never has or if it is more than three intervals old. A
local commit whose push failed does not count.

## Logs

Per-server stdout/stderr plus `supervisor.log` are written to `logs/` (untracked). The
supervisor logs health *transitions* rather than every poll, plus a heartbeat every 20
ticks, so a quiet log is normal and not a sign of a hang.

There is **no log rotation**. `logs/` grows without bound; prune it periodically.

## Tests

    python -m pytest -q