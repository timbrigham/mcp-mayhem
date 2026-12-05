"""CLI over the gitRobot library.

``core`` is a working tool with no MCP installed — the same separation the
sibling registry keeps, and for the same reason: if the server is down, the rules
still exist and can still be run by a human. Enforcement lives in the library;
this is a thin argument parser.

Exit codes: 0 success; 1 refusal / gate failure / git failure; 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from core import callctx
from core.engine import GitRobot
from core.errors import GitRobotError, RefusalError, UsageError

DEFAULT_REPO = os.environ.get("GITROBOT_REPO", r"C:\Workspace\ZeroParadox")
DEFAULT_DATA = os.environ.get("GITROBOT_DATA", "data/git_ops.jsonl")


def _robot(args) -> GitRobot:
    return GitRobot(args.repo, data_path=args.data, actor=args.actor)


def _emit(payload) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def cmd_read(args) -> int:
    _emit(_robot(args).read(args.op, args.args, repo_mode=args.repo_mode))
    return 0


def cmd_status(args) -> int:
    _emit(_robot(args).status())
    return 0


def cmd_stage(args) -> int:
    _emit(_robot(args).stage(args.paths, repo_mode=args.repo_mode))
    return 0


def cmd_commit(args) -> int:
    result = _robot(args).commit(args.message_file, reason=args.reason,
                                 repo_mode=args.repo_mode)
    _emit(result)
    return 0 if result.get("ok", True) else 1


def cmd_preflight(args) -> int:
    result = _robot(args).preflight(reason=args.reason, wait=args.wait)
    _emit(result)
    return 0 if result.get("passed", True) else 1


def cmd_push(args) -> int:
    # ⚠ Blocks by default (engine `wait=True`): the CLI has neither the 300s call window
    # nor the supervisor health poll, and an exit code that reported success for a push
    # still running would be worse than a slow command. Only the MCP tool opts out.
    result = _robot(args).push(args.branch, reason=args.reason,
                               repo_mode=args.repo_mode)
    _emit(result)
    return 0 if result.get("ok", True) else 1


def cmd_worktree(args) -> int:
    _emit(_robot(args).worktree(args.action, ref=args.ref, name=args.name))
    return 0


def cmd_explain(args) -> int:
    _emit(_robot(args).explain(args.refusal_id))
    return 0


def cmd_history(args) -> int:
    _emit(_robot(args).history(limit=args.limit))
    return 0


# -- the SQLite audit log (GITROBOT_AUDIT_BACKEND=sqlite); see core/audit.py and
#    mcpcommon/sqlitelog.py. These do not build a GitRobot, so they never need the repository.

def _sqlite_log(args):
    from core.audit import INDEX_COLUMNS, INDEXES
    from mcpcommon.sqlitelog import SqliteLog
    return SqliteLog(str(args.data) + ".sqlite3", INDEX_COLUMNS, INDEXES)


def _log_call(fn):
    from core.errors import AuditUnavailable
    from mcpcommon.sqlitelog import LogUnavailable, LogUsage
    try:
        return fn()
    except LogUsage as exc:
        raise UsageError(str(exc)) from exc
    except LogUnavailable as exc:
        raise AuditUnavailable(str(exc)) from exc


def cmd_audit_db_import(args) -> int:
    log = _sqlite_log(args)
    _emit(_log_call(lambda: log.import_jsonl(args.data)))
    return 0


def cmd_audit_db_export(args) -> int:
    log = _sqlite_log(args)
    _emit(_log_call(lambda: log.export(args.dest or args.data)))
    return 0


def cmd_audit_db_mirror(args) -> int:
    """Append new rows to the side mirror (default --data). With --verify, the whole database is
    verified and every mirror line compared, and the printed sha256 is what a backup must carry."""
    log = _sqlite_log(args)
    _emit(_log_call(lambda: log.mirror(args.dest or args.data, verify=args.verify)))
    return 0


def cmd_audit_db_verify(args) -> int:
    """Structural verification, read-only. Exit 1 when anything does not verify."""
    log = _sqlite_log(args)
    if not log.db_path.exists():
        raise UsageError(f"no audit database at {log.db_path}; create it with "
                         f"`python -m core.cli --data {args.data} audit-db-import`")
    report = _log_call(log.verify)
    _emit(report)
    return 1 if report["problems"] else 0


def cmd_audit_db_ack(args) -> int:
    """After a deliberate emergency edit (a #sudo action): re-stamp every hash and the head from
    the bytes as they now stand."""
    log = _sqlite_log(args)
    _emit(_log_call(log.restamp))
    return 0


def cmd_fetch(args) -> int:
    _emit(_robot(args).fetch(prune=args.prune, reason=args.reason,
                             repo_mode=args.repo_mode)); return 0


def cmd_switch(args) -> int:
    _emit(_robot(args).switch(args.branch, create=args.create, reason=args.reason)); return 0


def cmd_merge(args) -> int:
    _emit(_robot(args).merge(args.branch, reason=args.reason)); return 0


def cmd_rebase(args) -> int:
    _emit(_robot(args).rebase(args.onto, reason=args.reason)); return 0


def cmd_branch_delete(args) -> int:
    _emit(_robot(args).branch_delete(args.name, reason=args.reason)); return 0


def cmd_tag_create(args) -> int:
    _emit(_robot(args).tag_create(args.name, reason=args.reason,
                                  message_file=args.message_file)); return 0


def cmd_remove_files(args) -> int:
    _emit(_robot(args).remove_files(args.paths, reason=args.reason, cached=args.cached,
                                    repo_mode=args.repo_mode)); return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gitrobot",
        description="Mediated git for one repository: destructive operations refused, "
                    "mutating operations gated and audited, reads passed through.")
    p.add_argument("--repo", default=DEFAULT_REPO,
                   help="the ONE repository this may act on (env GITROBOT_REPO)")
    p.add_argument("--data", default=DEFAULT_DATA,
                   help="append-only operation log (env GITROBOT_DATA)")
    p.add_argument("--actor", default=os.environ.get("GITROBOT_ACTOR", "cli"),
                   help="actor recorded in the log")
    p.add_argument("--repo-mode", default="main", dest="repo_mode",
                   help="'main' or '.claude-local' (a named nested repo, never a path)")
    sub = p.add_subparsers(dest="command", required=True)

    # REMAINDER so flags reach the allow-list check instead of argparse:
    # `read log -1 --oneline` must arrive as args, not die as an unknown option.
    r = sub.add_parser("read", help="allow-listed read-only git")
    r.add_argument("op")
    r.add_argument("args", nargs=argparse.REMAINDER)
    r.set_defaults(func=cmd_read)

    sub.add_parser("status", help="tree, branch, unpushed, and what would block a push"
                   ).set_defaults(func=cmd_status)

    # REMAINDER for the same reason, and additionally so `stage -A` reaches the
    # REFUSAL (with its explanation) rather than an argparse usage error, which
    # would teach nothing about why bulk staging is refused here.
    s = sub.add_parser("stage", help="stage NAMED paths (no bulk form)")
    s.add_argument("paths", nargs=argparse.REMAINDER)
    s.set_defaults(func=cmd_stage)

    c = sub.add_parser("commit", help="commit the staged index; message read from a FILE")
    c.add_argument("message_file")
    c.add_argument("--reason", default=None)
    c.set_defaults(func=cmd_commit)

    f = sub.add_parser("preflight", help="run the pre-push pipeline WITHOUT pushing")
    f.add_argument("--reason", default=None)
    f.add_argument("--no-wait", dest="wait", action="store_false", default=True,
                   help="return immediately (the MCP default). The CLI blocks by default: "
                        "it has neither a call window nor a health poll to outlive")
    f.set_defaults(func=cmd_preflight)

    u = sub.add_parser("push", help="push a branch (requires a passing preflight for HEAD)")
    u.add_argument("branch")
    u.add_argument("--reason", required=True)
    u.set_defaults(func=cmd_push)

    w = sub.add_parser("worktree", help="private throwaway checkouts")
    w.add_argument("action", choices=["add", "list", "remove", "prune"])
    w.add_argument("--ref", default=None)
    w.add_argument("--name", default=None)
    w.set_defaults(func=cmd_worktree)

    ft = sub.add_parser("fetch", help="update remote-tracking refs (destroys nothing)")
    ft.add_argument("--prune", action="store_true")
    ft.add_argument("--reason", default=None)
    ft.set_defaults(func=cmd_fetch)

    sw = sub.add_parser("switch", help="move HEAD to another branch (refused if dirty)")
    sw.add_argument("branch")
    sw.add_argument("--create", action="store_true")
    sw.add_argument("--reason", default=None)
    sw.set_defaults(func=cmd_switch)

    mg = sub.add_parser("merge", help="merge a branch into HEAD (refused if dirty)")
    mg.add_argument("branch")
    mg.add_argument("--reason", required=True)
    mg.set_defaults(func=cmd_merge)

    rb = sub.add_parser("rebase", help="rebase HEAD (refused if dirty or already pushed)")
    rb.add_argument("onto")
    rb.add_argument("--reason", required=True)
    rb.set_defaults(func=cmd_rebase)

    bd = sub.add_parser("branch-delete", help="safe branch delete (never -D)")
    bd.add_argument("name")
    bd.add_argument("--reason", required=True)
    bd.set_defaults(func=cmd_branch_delete)

    tc = sub.add_parser("tag-create", help="create an annotated tag (no deletion verb)")
    tc.add_argument("name")
    tc.add_argument("--reason", required=True)
    tc.add_argument("--message-file", dest="message_file", default=None)
    tc.set_defaults(func=cmd_tag_create)

    rf = sub.add_parser("remove-files", help="git rm on NAMED paths")
    rf.add_argument("paths", nargs="+")
    rf.add_argument("--reason", required=True)
    rf.add_argument("--cached", action="store_true")
    rf.set_defaults(func=cmd_remove_files)

    e = sub.add_parser("explain", help="why an operation was refused")
    e.add_argument("refusal_id")
    e.set_defaults(func=cmd_explain)

    h = sub.add_parser("history", help="the append-only operation log")
    h.add_argument("--limit", type=int, default=20)
    h.set_defaults(func=cmd_history)

    sub.add_parser("audit-db-import", help="build <data>.sqlite3 from --data; installed only if "
                   "its export is byte-identical").set_defaults(func=cmd_audit_db_import)
    ax = sub.add_parser("audit-db-export", help="export the audit database to JSONL, every line "
                        "checked")
    ax.add_argument("--dest", default=None, help="default: --data")
    ax.set_defaults(func=cmd_audit_db_export)
    am = sub.add_parser("audit-db-mirror", help="append new rows to the side mirror (default: "
                        "--data); --verify checks everything and prints the sha256")
    am.add_argument("--dest", default=None)
    am.add_argument("--verify", action="store_true")
    am.set_defaults(func=cmd_audit_db_mirror)
    sub.add_parser("audit-db-verify", help="structural verification of the audit database (exit "
                   "1 on any problem)").set_defaults(func=cmd_audit_db_verify)
    sub.add_parser("audit-db-ack", help="#sudo: re-stamp hashes after a deliberate emergency "
                   "edit").set_defaults(func=cmd_audit_db_ack)

    return p


def _utf8_stdout() -> None:
    """⚠ Refusal text carries ⚠ and — , and a Windows console defaults to cp1252.
    Without this the tool raises UnicodeEncodeError and prints NOTHING — the
    refusal that matters most would crash instead of explaining itself. Measured
    2026-08-23 while proving the ledger gate.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdout()
    callctx.set_caller("cli", None)        # the CLI has no session; recorded as null
    parser = build_parser()
    # argparse claims a leading-dash token for itself before REMAINDER can see it,
    # so `gitrobot stage -A` would die as "unrecognized arguments" — a usage error
    # that teaches nothing and invites the caller to reach for raw git instead.
    # Hand the leftovers to the operation so it produces its REFUSAL, which
    # explains why bulk staging is refused and what to do instead. Argument ORDER
    # is not preserved by this merge; legitimate paths never begin with '-', so the
    # only thing affected is the shape of a message that is about to refuse anyway.
    args, extra = parser.parse_known_args(argv)
    if extra:
        if getattr(args, "command", None) == "stage":
            args.paths = list(args.paths) + extra
        elif getattr(args, "command", None) == "read":
            args.args = list(args.args) + extra
        else:
            parser.error("unrecognized arguments: " + " ".join(extra))
    try:
        return args.func(args)
    except RefusalError as exc:
        print(str(exc), file=sys.stderr)
        if exc.refusal_id:
            print(f"\n(refusal id {exc.refusal_id})", file=sys.stderr)
        return 1
    except UsageError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except GitRobotError as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
