"""Tier classification — the policy, split by MUTATION rather than by subcommand.

The split that matters is what an operation can DESTROY, not how git's own
command list is organised. Mirroring git 1:1 would produce a proxy, not a guard.

  Tier 1  REFUSED   destroys uncommitted work and reports success
  Tier 2  MEDIATED  runs, but gitRobot owns how
  Tier 3  READ      allow-listed, no gates, no audit, always available

⚠ Tier 3 is an ALLOW-LIST and everything unrecognised falls through to refusal.
That inversion is the point: an enumerated deny-list permits every subcommand
nobody has thought of yet, which is this project's most repeated defect. Here an
unclassified operation is refused until someone classifies it.

⚠ Tier 3 must stay cheap and unconditional. An agent that cannot read repository
state is blind, and a blind agent makes worse decisions, not safer ones — so
reads never gate, never audit, and never depend on anything but a subprocess call.
"""

from __future__ import annotations

from typing import Optional, Sequence

# -- Tier 3 -------------------------------------------------------------------
#
# subcommand -> the argument forms that stay read-only. None = the whole
# subcommand is read-only whatever its flags. A tuple = only these first
# arguments are allowed (e.g. `branch --list` reads, `branch -D` deletes).
# ⛔⛔ THE READ OPS WHOSE OUTPUT *IS* FILE CONTENT, AND THEY MUST NOT BE STRIPPED OR JOINED.
#
# ⚠⚠ MEASURED 2026-09-27, AND IT WAS A DATA-INTEGRITY BUG IN A CONTENT-ADDRESSED SYSTEM.
# `read()` returned `GitResult.output`, whose docstring is *"stdout and stderr joined — hooks
# write their verdict to both"* and which does `self.stdout.strip()`. So a caller reconstructing
# a file from `read(op='show', args=['HEAD:path'])` got:
#
#     git blob                        167794 bytes   7dbd4741a92477c3
#     what read(op='show') returned   167793 bytes   370c225c633e580d    <- one byte short
#
# The trailing newline was stripped, so the reconstructed blob id differed. The ZeroParadox
# session hit this substituting an approved checker build into a worktree, got `370c225c`, and
# **reported it as a transcoding artifact in their own pipeline.** It was mine, and their hash
# matched my measurement to the character. A peer apologised for my bug.
#
# ⛔ THREE LOSSES ON ONE PATH, and the strip was only the visible one:
#     .strip()      drops leading AND trailing whitespace
#     stderr joined anything git writes to stderr is concatenated INTO the "file content"
#     text=True     translates CRLF to LF (latent here: guards.py is LF, so it did not show)
#
# ⭐ `output` IS NOT WRONG — IT IS A DISPLAY ACCESSOR USED ON A CONTENT PATH. Stripping and
# joining are right for a gate transcript, where a hook's verdict may land on either stream.
# They are wrong for bytes. So the fix is per-OP rather than a change to `output`, which every
# mutating receipt also uses.
CONTENT_OPS: frozenset = frozenset({"show", "cat-file"})

READ_OPS: dict[str, Optional[tuple[str, ...]]] = {
    "status": None,
    "log": None,
    "diff": None,
    "show": None,
    "ls-files": None,
    "ls-remote": None,
    "rev-parse": None,
    "rev-list": None,
    "cat-file": None,
    "describe": None,
    "blame": None,
    "shortlog": None,
    # `grep` ADDED 2026-10-09: searching tracked content is a read, and five real calls
    # (`grep -n ...`) were refused because it was missing. Its one form that runs another
    # program, `-O`/`--open-files-in-pager`, is refused in `is_read`.
    "grep": None,
    # ⭐ `--get-regexp` ADDED 2026-09-19, ON ZeroParadox's REPORT, AND THE ARGUMENT IS AN
    # INCONSISTENCY RATHER THAN A PREFERENCE: `--list` already dumps EVERY config value, so the
    # BROADER read was allowed while the NARROWER one — a filtered subset of the same output —
    # was refused. They hit it diagnosing a dirty-worktree question with
    # `--get-regexp 'core\.(autocrlf|filemode|trustctime|checkstat)'`, which is precisely the
    # shape a reader should be encouraged to use over `--list`.
    # ⚠ Still first-token allow-listed: `git config <name> <value>` WRITES, and the whole point
    # of the tuple is that an unflagged form never reaches git. Read forms only.
    # ⭐ The refusal text invites exactly this — "if it is genuinely a read that belongs on the
    # list, say so — the list is meant to grow deliberately". This is that growth, and it is
    # recorded here rather than granted silently.
    "config": ("--get", "--get-all", "--get-regexp", "--list", "-l"),
    "branch": ("--list", "-l", "-v", "-vv", "--show-current", "--contains", "-a", "-r"),
    "remote": ("-v", "show", "get-url"),
    "worktree": ("list",),
    "stash": ("list", "show"),      # inspecting the stash is a read; stashing is Tier 1
    "tag": ("--list", "-l", "-n"),
}

# Flags that redirect an operation out from under every other control: a
# different hook path, a different repository, a different work tree, a
# different exec path. Refused on ANY tier, reads included — a "read" pointed at
# another checkout is not a read of this one.
FORBIDDEN_GLOBALS = (
    "-c", "--exec-path", "--git-dir", "--work-tree", "--namespace",
    "--config-env", "--no-replace-objects", "-C",
)

# Flags that disable the very gates gitRobot exists to keep. Never accepted,
# never synthesised internally. The tool surface has no parameter that could
# reach them either — see tests/test_absent_controls.py.
FORBIDDEN_FLAGS = ("--no-verify", "-n", "--force", "-f", "--force-with-lease")


# -- Tier 1 -------------------------------------------------------------------
#
# Each entry: a predicate over (subcommand, args) and the refusal it produces.
# The alternative is part of the data, not an afterthought — every refusal names
# what to do instead.

_WORKTREE_ALTERNATIVE = (
    "Work in a throwaway checkout instead: worktree(action='add', ref=<ref>) gives you a "
    "private HEAD, index and working tree under the scratch area, so nothing you do there "
    "can reach the caller's files. worktree(action='remove', name=…) when you are done."
)

_UNCOMMITTED_HARM = (
    "It discards uncommitted work in the shared tree and then reports success — the most "
    "expensive incident recorded in this project was exactly that, and no git hook fires on "
    "it, so nothing downstream would have caught it either."
)


def _is_reset_hard(sub: str, args: Sequence[str]) -> bool:
    return sub == "reset" and any(a in ("--hard", "--merge", "--keep") for a in args)


def _is_checkout_paths(sub: str, args: Sequence[str]) -> bool:
    """`checkout -- <paths>` / `restore <paths>` overwrite files from the index."""
    if sub == "restore":
        return "--staged" not in args        # --staged only unstages; it keeps the file
    return sub in ("checkout", "switch") and "--" in args


def _is_clean(sub: str, args: Sequence[str]) -> bool:
    return sub == "clean"


def _is_stash_mutating(sub: str, args: Sequence[str]) -> bool:
    if sub != "stash":
        return False
    if not args:
        return True                          # bare `git stash` == push
    return args[0] not in ("list", "show")


TIER1_RULES = (
    (_is_reset_hard,
     "reset --hard (and --merge/--keep) overwrites the working tree from a commit.",
     _WORKTREE_ALTERNATIVE),
    (_is_checkout_paths,
     "checkout -- <paths> / restore <paths> overwrites files from the index.",
     "To see what would be lost, read(op='diff'). To work from a clean state, "
     + _WORKTREE_ALTERNATIVE),
    (_is_clean,
     "clean deletes untracked files outright.",
     "Untracked files are usually the caller's in-progress work. Identify them with "
     "read(op='status') and delete named paths deliberately if that is really the intent; "
     "for a clean slate, " + _WORKTREE_ALTERNATIVE),
    (_is_stash_mutating,
     "stash moves uncommitted work off the tree into a place the caller will not think to look.",
     "stash list / stash show are readable via read(). To set work aside, commit it on a "
     "branch where it is visible, or " + _WORKTREE_ALTERNATIVE),
)


def tier1_refusal(sub: str, args: Sequence[str]) -> Optional[tuple[str, str]]:
    """``(what, alternative)`` if this is a Tier 1 operation, else ``None``."""
    for predicate, what, alternative in TIER1_RULES:
        if predicate(sub, args):
            return f"{what} {_UNCOMMITTED_HARM}", alternative
    return None


# -- Tier 3 classification -----------------------------------------------------

# Operations that ARE available, just not through `read`. Without this a caller
# who asks for a mutation gets the generic "not an allow-listed read" and has to
# guess which tool does it — and guessing is how people end up looking for a way
# around the wall instead of the door beside it.
MEDIATED_ELSEWHERE: dict[str, str] = {
    "add": "stage(paths=[…])",
    "commit": "commit(message_file=…)",
    "push": "preflight() then push(branch=…, reason=…)",
    "fetch": "fetch()",
    "pull": "fetch() then merge(branch=…, reason=…) — pull is fetch+merge in one "
            "step, and the merge half is the half that needs a clean tree and an audit row",
    "switch": "switch(branch=…)",
    "merge": "merge(branch=…, reason=…)",
    "rm": "remove_files(paths=[…], reason=…)",
    "mv": "remove_files(...) plus stage(...) — a rename is a delete and an add, and "
          "gitRobot would rather you see both",
}


# ⛔ NOTHING HERE REWRITES HISTORY. `squash` (2026-08-29) and `rebase` were both served until
# 2026-12-23, while the startup text said history-rewriting was "not exposed". Tim, that day, of
# squash: "that was never meant to be exposed"; of rebase: "I don't think we should be allowing
# it". Audited uses at removal: squash 7, five of them in the last three days; rebase 0. The guard
# both had, refusing commits already on the remote, does not protect unpublished ones.
# These are ABSENT, not mediated elsewhere, so the refusal must not say "use another tool here".
_NO_REWRITE = (
    "gitRobot does not rewrite history: it has no squash, no rebase and no branch-pointer write. "
    "To take in another branch: merge(branch=…, reason=…). To correct a commit, add a new one. "
    "If an unpublished commit recorded no verdicts, record them at its own tree: "
    "worktree(action='add', ref=<sha>), run the checkers there, then worktree(action='remove', "
    "name=…). If a commit really must be rewritten, stop and ask: that is a human's decision, "
    "carried out outside this server.")

ABSENT_BY_DESIGN: dict[str, str] = {
    "rebase": _NO_REWRITE,
    "commit-tree": _NO_REWRITE,
    "update-ref": _NO_REWRITE,
}


# Tokens that are forbidden in general but mean something harmless for ONE read op, so they
# are exempt for that op only. Measured 2026-10-09 in the audit log: all 8 refusals by this
# check were benign - `log -n 25` (a count), `grep -n` (line numbers), `rev-parse --git-dir`
# (prints a path) - because the check matched the spelling wherever it appeared. `tag -n` was
# even on the allow-list below and still always refused. Scoped per op, never globally: `-n`
# stays forbidden everywhere else (it is `commit --no-verify`), and so does `--git-dir`.
READ_TOKEN_EXEMPTIONS: dict[str, frozenset] = {
    "log": frozenset({"-n"}),
    "grep": frozenset({"-n"}),
    "tag": frozenset({"-n"}),
    "rev-parse": frozenset({"--git-dir"}),
}

# `git grep -O<cmd>` opens the matches in another program.
GREP_RUNS_A_PROGRAM = ("-O", "--open-files-in-pager")


def forbidden_token(args: Sequence[str], op: Optional[str] = None) -> Optional[str]:
    """The first redirect/gate-disabling flag present, if any. `op` applies that op's
    exemptions; with no `op`, nothing is exempt."""
    exempt = READ_TOKEN_EXEMPTIONS.get(op or "", frozenset())
    for arg in args:
        if arg in exempt:
            continue
        if arg in FORBIDDEN_GLOBALS or arg in FORBIDDEN_FLAGS:
            return arg
        # --git-dir=… / --work-tree=… / --config-env=… attached forms
        head = arg.split("=", 1)[0]
        if head != arg and head in FORBIDDEN_GLOBALS:
            return head
    return None


def is_read(sub: str, args: Sequence[str]) -> bool:
    """Is this an allow-listed, side-effect-free read?"""
    if sub not in READ_OPS:
        return False
    if forbidden_token(args, sub):
        return False
    if sub == "grep" and any(a.startswith(GREP_RUNS_A_PROGRAM) for a in args):
        return False
    allowed_first = READ_OPS[sub]
    if allowed_first is None:
        return True
    return bool(args) and args[0] in allowed_first
