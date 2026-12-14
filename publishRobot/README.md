# publishRobot

Public GitHub posts (issues, comments, labels, close-with-comment, discussions) on allow-listed
repositories, queued by an agent and sent only when a human approves the exact bytes.

## Why

An agent with a raw GitHub write tool can publish without review, so agents here are denied
every public GitHub write. Pasting every reply by hand does not scale once there is regular
follow-up traffic, so this server is the sanctioned route: the agent drafts, the human approves,
and the server posts exactly what was approved.

## The flow

    queue(action, repo, ..., body | body_file, reason)   any agent. Stores the payload and its
                                                         sha256. Posts nothing.
    pending()                                            every queued entry, full payload.
    approve(id, action, repo, ...every field...)         publishApprove only. Posts if every
                                                         field equals the queued copy. Once.
    withdraw(id, reason)                                 a queued entry can never be approved.
    history(limit)                                       one audit row per attempt.

`approve` restates the whole payload because its arguments are what the approving human reads in
the permission prompt. The server compares each one with the stored copy and refuses on any
difference, so what is shown is what is posted. Changed text is a new queue entry and a new
approval, never an old approval reused.

Actions: `issue_create`, `issue_comment`, `issue_close`, `issue_label`, `discussion_create`,
`discussion_comment`. That is the complete list. There are no repository-level writes (commits,
branches, pull requests, merges, releases), and a test fails if a verb is added.

## Two servers, one queue

    publishRobot     :8012   queue, pending, withdraw, history   registered for every project
    publishApprove   :8013   approve                             registered for one project only

Approval lives on its own server so that drafting agents simply do not have it. A `deny` rule
that every drafting project must remember to add is a fence that eventually gets forgotten; a
tool that is never registered there cannot be called.

Both read the same `PUBLISHROBOT_*` environment, so they share one queue directory, and every
queue read-decide-write runs under an OS file lock (`queue.lock`), so a withdraw cannot race an
approve across the two processes.

## What makes approval hold, outside this repository

- Registration scope: run
  `claude mcp add --transport http --scope local publishApprove http://127.0.0.1:8013/mcp`
  from the approving project only.
- An `ask` permission rule for `mcp__publishApprove__approve` in that project, so every call
  prompts the human. An `ask` rule still prompts when the client is in auto mode.

The servers use HTTP rather than stdio, which proved unreliable in this setup. The ports are
reachable by any local process; defending against hostile local processes is outside the threat
model.

## Fails closed

Each of these refuses before anything reaches GitHub, and the refusal says what would satisfy it:

- an allow-list that is absent, unreadable or empty;
- a repository not on it (checked at queue time and again at approve time);
- approved fields that differ from the queued copy;
- a queue file edited out of band (hash mismatch);
- an entry already posted, withdrawn, failed, or stuck mid-post;
- no tracker configured, or the tracker file missing.

A GitHub failure is recorded as `failed`, and the entry cannot be re-approved; queue it again. A
two-step action reports the half that landed (for example an `issue_close` whose comment posted
and whose close did not).

## Configuration

    PUBLISHROBOT_TRACKER   an existing file; one line is appended per post. Required.
    PUBLISHROBOT_DATA      queue.jsonl and audit.jsonl (default ./data, gitignored)
    PUBLISHROBOT_CONFIG    the allow-list (default ./config/publish.v1.json)
    PUBLISHROBOT_ACTOR     actor recorded in the audit (default mcp)
    PUBLISHROBOT_HOST / PUBLISHROBOT_PORT       default 127.0.0.1 / 8012
    PUBLISHAPPROVE_HOST / PUBLISHAPPROVE_PORT   default 127.0.0.1 / 8013

The allow-list is a JSON file with a `repos` array of `owner/name` strings. Adding a repository
is the account owner's decision, because posts go out as that account. The shipped file is the
author's allow-list; replace it with yours.

Posts go through `gh api` as the account `gh` is logged in as, with the request body sent from a
file so the stored bytes are the bytes sent.

## Not yet built

- email, on the same queue and approve shape;
- a server-checked review result bound to the bytes. Reviewing a draft before approval is a
  process rule today, not something the server enforces.

## Tests

    python -m pytest -q
