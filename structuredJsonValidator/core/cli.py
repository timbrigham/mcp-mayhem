"""CLI over the handler library (spec §12 milestone 5).

Enforcement lives in the library, not here (spec §4 principle 4) — the CLI is a
thin argument parser that calls :class:`core.engine.Registry`. It defaults to the
Lean consumer; a different consumer would ship its own tiny entry point or extend
``--consumer``.

Exit codes: 0 success; 1 validation/integrity/operation failure; 2 usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from core.errors import IntegrityError, OperationError, ValidationError


def _load_store(args) -> Any:
    if args.consumer == "incidents":
        # A separate store file holding only the incidents collection (consumers/incidents).
        from consumers.incidents import build_incident_store

        return build_incident_store(args.data, actor=args.actor)
    if args.consumer != "lean":
        print(f"unknown consumer {args.consumer!r} (wired up: lean, incidents)", file=sys.stderr)
        raise SystemExit(2)
    from consumers.store import build_store

    return build_store(args.data, actor=args.actor)


def _parse_scalar(text: str) -> Any:
    """Parse a CLI value as JSON when possible (numbers, booleans, null, quoted
    strings); otherwise treat it as a bare string."""
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return text


def _parse_kv_list(pairs: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for pair in pairs:
        if "=" not in pair:
            print(f"expected key=value, got {pair!r}", file=sys.stderr)
            raise SystemExit(2)
        key, _, value = pair.partition("=")
        out[key] = _parse_scalar(value)
    return out


def _emit(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


# -- command handlers ---------------------------------------------------------

def cmd_validate(args) -> int:
    store = _load_store(args)
    violations = store.validate()
    if violations:
        print(f"INVALID — {len(violations)} violation(s):", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1
    print("VALID")
    return 0


def cmd_seal(args) -> int:
    store = _load_store(args)
    try:
        record = store.seal()
    except ValidationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"SEALED — baseline hash {record['resulting_sha256']}")
    return 0


def cmd_verify_integrity(args) -> int:
    store = _load_store(args)
    try:
        sha = store.verify_integrity()
    except IntegrityError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"OK — file matches last audit hash {sha}")
    return 0


def cmd_get(args) -> int:
    store = _load_store(args)
    entry = store.get(args.collection, args.id)
    if entry is None:
        print(f"no entry with id {args.id!r} in {args.collection!r}", file=sys.stderr)
        return 1
    _emit(entry)
    return 0


def cmd_find(args) -> int:
    store = _load_store(args)
    filters = _parse_kv_list(args.filters)
    results = store.find(args.collection, **filters)
    _emit(results)
    print(f"{len(results)} match(es)", file=sys.stderr)
    return 0


def cmd_history(args) -> int:
    store = _load_store(args)
    _emit(store.history(args.id))
    return 0


def cmd_view(args) -> int:
    store = _load_store(args)
    try:
        print(store.export_view(args.collection, args.kind))
    except OperationError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


def cmd_export(args) -> int:
    store = _load_store(args)
    try:
        result = store.export_full(args.to)
    except (ValidationError, IntegrityError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(
        f"EXPORTED {result['entries']} entr(ies) -> {result['dest']}\n"
        f"  artifact sha256 {result['export_sha256']}\n"
        f"  source   sha256 {result['source_sha256']}"
    )
    return 0


def cmd_apply(args) -> int:
    store = _load_store(args)
    if args.json is not None:
        try:
            params = json.loads(args.json)
        except ValueError as exc:
            print(f"--json is not valid JSON: {exc}", file=sys.stderr)
            return 2
        if not isinstance(params, dict):
            print("--json must be a JSON object of params", file=sys.stderr)
            return 2
    else:
        params = _parse_kv_list(args.set)
    try:
        result = store.apply(args.collection, args.op, params)
    except (ValidationError, IntegrityError, OperationError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    _emit(result)
    return 0


def cmd_check_head(args) -> int:
    """HEAD correspondence: does the registry still describe the source tree?
    (interop #16b/#17). Exits 1 on drift so it can gate a pre-push hook."""
    from consumers.store import head_correspondence

    store = _load_store(args)
    try:
        report = head_correspondence(store.load(), root=args.root, tier=args.tier,
                                     limit=args.limit)
    except OperationError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    _emit(report)
    return 0 if report["ok"] else 1


def cmd_backup_export(args) -> int:
    """Copy the registry and its audit log, as ONE consistent pair, into a backup directory.

    Added 2026-12-15 after a restore drill found the registry (37 MB) and its audit log had NO
    off-machine copy: `data/*` is gitignored in this public repo. The supervisor runs this before
    each backup of the private run-data repo, so the pair travels with the ledger and the audit.

    ⚠ A PAIR, NOT TWO FILES. The registry is replaced atomically and the audit is appended, by
    separate writes, so a copy taken between them would pair a registry with an audit that does
    not describe it. Consistency is CHECKED, not assumed: the registry's sha256 must equal the
    last audit record's `resulting_sha256`, the same test `verify-integrity` applies. A mismatch
    is retried briefly (a write was in flight), then reported as exit 3 (could not decide), never
    as a copy: an unverified backup reads as success right up until it is restored.

    Prints `{"dest", "sha256", "records"}`, which is the supervisor's export contract.
    """
    import hashlib
    import os
    import time
    from pathlib import Path

    from core.audit import default_audit_path

    data = Path(args.data)
    audit = default_audit_path(data)
    dest = Path(args.dest)
    for attempt in range(10):
        audit_bytes = audit.read_bytes()
        data_bytes = data.read_bytes()
        lines = [ln for ln in audit_bytes.split(b"\n") if ln.strip()]
        if not lines:
            print(f"no audit log at {audit}: the registry is unmanaged", file=sys.stderr)
            return 1
        sha = hashlib.sha256(data_bytes).hexdigest()
        if json.loads(lines[-1]).get("resulting_sha256") == sha and audit.read_bytes() == audit_bytes:
            break
        time.sleep(0.5)
    else:
        print("registry and audit log disagree after 10 tries (a write in flight, or drift: "
              "run verify-integrity)", file=sys.stderr)
        return 3

    dest.mkdir(parents=True, exist_ok=True)
    targets = ((dest / data.name, data_bytes), (dest / audit.name, audit_bytes))
    for path, blob in targets:
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "wb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    if hashlib.sha256((dest / data.name).read_bytes()).hexdigest() != sha:
        print("the copy does not hash to the verified registry", file=sys.stderr)
        return 1
    print(json.dumps({"dest": str(dest / data.name), "sha256": sha, "records": len(lines)}))
    return 0


# -- parser -------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sjv", description="Schema-enforced flat-file SSOT registry.")
    p.add_argument("--data", required=True, help="path to the flat JSON source of truth")
    p.add_argument("--consumer", default="lean", help="consumer wiring: lean (default) or incidents")
    p.add_argument("--collection", default="declarations",
                   help="target collection for get/find/view/apply (default: declarations; also 'claims')")
    p.add_argument("--actor", default="cli", help="actor recorded in the audit log")
    sub = p.add_subparsers(dest="command", required=True)

    sub.add_parser("validate", help="full-file conformance; exit 1 on any violation").set_defaults(func=cmd_validate)
    sub.add_parser("seal", help="adopt the current file as the managed baseline").set_defaults(func=cmd_seal)
    sub.add_parser("verify-integrity", help="check file hash vs last audit hash").set_defaults(func=cmd_verify_integrity)

    g = sub.add_parser("get", help="fetch one entry by id")
    g.add_argument("id")
    g.set_defaults(func=cmd_get)

    f = sub.add_parser("find", help="filter entries by dotted.path=value (AND)")
    f.add_argument("filters", nargs="*", help="e.g. disposition=\"pending\" ontology.domain=\"number\"")
    f.set_defaults(func=cmd_find)

    h = sub.add_parser("history", help="read the audit log (optionally one entry)")
    h.add_argument("--id", default=None)
    h.set_defaults(func=cmd_history)

    v = sub.add_parser("view", help="render a projection view")
    v.add_argument("kind")
    v.set_defaults(func=cmd_view)

    e = sub.add_parser("export", help="publish the full validated registry to a path")
    e.add_argument("--to", required=True, help="destination path for the deterministic dump")
    e.set_defaults(func=cmd_export)

    b = sub.add_parser("backup-export",
                       help="copy the registry and its audit log, verified as a consistent pair")
    b.add_argument("--dest", required=True, help="backup directory (the private run-data repo)")
    b.set_defaults(func=cmd_backup_export)

    c = sub.add_parser("check-head",
                       help="check the registry against the source tree (drift -> exit 1)")
    c.add_argument("--root", default=".", help="Lean source root that new.file is relative to")
    c.add_argument("--tier", default="paths", choices=["paths", "names"],
                   help="paths: new.file resolves on disk (cheap). names: the decl is declared there too")
    c.add_argument("--limit", type=int, default=25, help="max offenders to list")
    c.set_defaults(func=cmd_check_head)

    a = sub.add_parser("apply", help="run a write operation (verb)")
    a.add_argument("op", help="operation name, e.g. rename, drop, annotate")
    a.add_argument("--json", default=None, help="params as a JSON object")
    a.add_argument("--set", nargs="*", default=[], help="params as key=value (values JSON-parsed)")
    a.set_defaults(func=cmd_apply)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
