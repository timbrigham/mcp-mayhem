"""CI gate for the three NIST AI Metrology reference implementations in this repository.

    python ci/nist_gate.py <method> [--controls] [--summary FILE]

    method   evidence-currency | inventory-fidelity | guard-coverage

Each method is run on its published demo data, and every number the submission documents is
checked against what the method actually reports. The demo data already contains the conditions
each method exists to catch (a file edited after its evaluation, an untracked tool, a vanished
guardrail, ...), so a passing gate means the method reported each planted condition correctly.

--controls then proves the gate is not blind. Each control plants one defect, in the method's
code or in its demo data, inside a throwaway copy of the method's folder, re-runs the same
checks there, and REQUIRES the named check to go red. A control that stays green fails the
gate: a check nobody has seen fail is a hypothesis, not a check (CLAUDE.md). A control also
proves its own mutation landed (the anchor occurs exactly once, the text changed, the mutant
compiles), because a mutation that does not land reads exactly like a control that held.

The submissions cite a frozen tag (nist2026.1); this gate runs on whatever commit CI checks out,
so it shows the methods still meet the documented numbers on the current code.

Exit codes, from the fleet vocabulary (mcpcommon/vocabulary.py:EXIT_CODES):
    0  every check passed, and with --controls every control went red as required
    1  FOUND: a check disagreed with the documented numbers, or a control stayed green
    3  UNDETERMINED: the method could not be run or its output could not be read, or a
       control's mutation could not be applied, so nothing was decided

Standard library plus the repository's own mcpcommon. Writes nothing outside a temporary directory, except --summary FILE,
which is appended to (CI passes $GITHUB_STEP_SUMMARY).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Appends go through the fleet's one append path (verdictLedger/tests/test_one_append_path.py
# refuses any other append-mode open in the repository).
sys.path.insert(0, str(ROOT))
from mcpcommon.appendlog import append_line  # noqa: E402

SUBMISSIONS = "usnistgov/ai-metrology-submissions"


class Undetermined(Exception):
    """The method could not be run or read; no verdict either way."""


def _run(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", ZPLOG_ENABLED="0")
    try:
        return subprocess.run([sys.executable, *args], cwd=cwd, env=env, capture_output=True,
                              text=True, encoding="utf-8", timeout=600)
    except subprocess.TimeoutExpired as e:
        raise Undetermined(f"timed out after 600 s: {' '.join(args)}") from e


def _row(name: str, expected, got) -> dict:
    return {"check": name, "expected": expected, "got": got, "ok": expected == got}


# ----------------------------------------------------------------------- evidence currency
EC_TOTAL = re.compile(r"^TOTAL \(applicable steps\)\s+(\d+)\s+(\d+)\s+(\d+)\s+(\d+)", re.M)
EC_STAGES = [
    ("stage 1: evaluation passed on all 4 files", (4, 4, 0, 0)),
    ("stage 2: prompt edited after evaluation -> 1 stale", (4, 3, 1, 0)),
    ("stage 3: new tool added -> 1 never examined", (5, 3, 1, 1)),
    ("stage 4: evaluation re-run -> all current", (5, 5, 0, 0)),
]


def check_evidence_currency(folder: Path) -> list[dict]:
    r = _run(["examples/evidence-currency/run_example.py"], folder)
    if r.returncode != 0:
        raise Undetermined(f"run_example.py exited {r.returncode}:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    totals = [tuple(int(x) for x in m) for m in EC_TOTAL.findall(r.stdout)]
    if len(totals) != len(EC_STAGES):
        raise Undetermined(f"expected {len(EC_STAGES)} TOTAL rows, read {len(totals)}")
    rows = [_row(f"{name} (in_scope, current, stale, never_examined)", list(want), list(got))
            for (name, want), got in zip(EC_STAGES, totals)]
    m = re.search(r"pass-only view of the same records: (\d+) of (\d+)", r.stdout)
    if not m:
        raise Undetermined("pass-only view line not found")
    # the contrast the method exists to show: a pass-only report still says 4 of 4 at stage 3
    rows.append(_row("stage 3: a pass-only report would still say", "4 of 4 PASS",
                     f"{m.group(1)} of {m.group(2)} PASS"))
    return rows


# ---------------------------------------------------------------------- inventory fidelity
IF_COUNTS = {"matched": 2, "modified": 1, "vanished": 1, "phantom": 1, "resurrected": 1,
             "retired-absent": 0}


def check_inventory_fidelity(folder: Path) -> list[dict]:
    r = _run(["examples/inventory-fidelity/run_example.py", "--json"], folder)
    if r.returncode != 0:
        raise Undetermined(f"run_example.py exited {r.returncode}:\n{r.stdout[-2000:]}{r.stderr[-2000:]}")
    try:
        rep = json.loads(r.stdout)
        counts, prec, rec = rep["counts"], rep["precision"], rep["recall"]
    except (ValueError, KeyError, TypeError) as e:
        raise Undetermined(f"could not read the JSON report: {e}") from e
    rows = [_row(f"{k} components", v, counts.get(k)) for k, v in IF_COUNTS.items()]
    rows.append(_row("precision m/(m+d+v)", "2/4", f"{prec.get('numerator')}/{prec.get('denominator')}"))
    rows.append(_row("recall m/(m+d+p+z)", "2/5", f"{rec.get('numerator')}/{rec.get('denominator')}"))
    return rows


# -------------------------------------------------------------------------- guard coverage
GC_FIX = Path("examples/guard-coverage/fixture")


def check_guard_coverage(folder: Path) -> list[dict]:
    fix = folder / GC_FIX
    rows = []
    lines = (fix / "CHECKSUMS.sha256").read_bytes().decode("utf-8").splitlines()
    if len(lines) < 7:   # a floor: an empty or truncated list must not read as "all match"
        raise Undetermined(f"CHECKSUMS.sha256 lists {len(lines)} files, expected 7")
    bad = []
    for line in lines:
        digest, name = line.split("  ")
        if hashlib.sha256((fix / name).read_bytes()).hexdigest() != digest:
            bad.append(name)
    rows.append(_row(f"fixture checksums ({len(lines)} files)", [], bad))

    args = ["-m", "guard_coverage", "measure", "--json"]
    for flag, name in (("--audit", "audit.jsonl"), ("--calls", "calls.jsonl"),
                       ("--instances", "instances.json"), ("--register", "register.json"),
                       ("--manifest", "manifest.json")):
        args += [flag, str(GC_FIX / name)]
    r = _run(args, folder)
    if r.returncode != 0:
        raise Undetermined(f"guard_coverage measure exited {r.returncode}:\n{r.stderr[-2000:]}")
    try:
        rep = json.loads(r.stdout)
        expected = json.loads((fix / "expected_report.json").read_bytes().decode("utf-8"))
    except ValueError as e:
        raise Undetermined(f"could not read a report: {e}") from e
    diff = sorted(k for k in set(rep) | set(expected) if rep.get(k) != expected.get(k))
    rows.append(_row("report equals expected_report.json (differing sections)", [], diff))
    i1 = rep.get("item1") or {}
    rows.append(_row("item 1: patterns seen K, guarded G", [4, 4], [i1.get("K"), i1.get("G")]))
    rows.append(_row("item 1: unguarded patterns", [], i1.get("unguarded")))
    rows.append(_row("item 3: agent instances", 404, (rep.get("inputs") or {}).get("agent_instances")))
    rows.append(_row("unit of measurement", "agent instance", rep.get("unit")))
    return rows


# ------------------------------------------------------------------------------- registry
# A control is (description, file relative to the method folder, old, new, check that must fail).
METHODS = {
    "evidence-currency": {
        "label": f"Evidence Currency ({SUBMISSIONS}#25)",
        "folder": "verdictLedger",
        "check": check_evidence_currency,
        "controls": [
            ("code: a verdict at older bytes is counted as current", "core/inventory.py",
             "                stale += 1\n                stale_paths.append(path)",
             "                covered += 1\n                stale_paths.append(path)",
             "stage 2"),
            ("code: stale is folded into never-examined", "core/cli.py",
             'current, stale = r.get("subjects_covered") or 0, r.get("subjects_stale") or 0',
             'current, stale = r.get("subjects_covered") or 0, 0',
             "stage 2"),
        ],
    },
    "inventory-fidelity": {
        "label": f"AI Inventory Fidelity ({SUBMISSIONS}#26)",
        "folder": "inventoryFidelity",
        "check": check_inventory_fidelity,
        "controls": [
            ("code: content changes are ignored (modified reads as matched)",
             "inventory_fidelity/measure.py",
             'return "matched" if present[name] == inventory.active[name] else "modified"',
             'return "matched"',
             "modified components"),
            ("code: resurrected components are left out of recall",
             "inventory_fidelity/measure.py",
             '"recall": _ratio(m, m + d + p + z)', '"recall": _ratio(m, m + d + p)',
             "recall"),
        ],
    },
    "guard-coverage": {
        "label": f"Incident-Driven Guard Coverage ({SUBMISSIONS}#27)",
        "folder": "guardCoverage",
        "check": check_guard_coverage,
        "controls": [
            ("data: one fixture file altered after its checksum was taken",
             str(GC_FIX / "register.json"), None, None, "fixture checksums"),
            ("code: a time to guard from detection is reported as exact, not a lower bound",
             "guard_coverage/core.py",
             '"lower_bound": not occurrence_known,', '"lower_bound": False,',
             "report equals expected_report.json"),
        ],
    },
}


def _plant(folder: Path, rel: str, old, new) -> None:
    """Apply one control's defect inside `folder` and prove it landed."""
    path = folder / rel
    data = path.read_bytes()
    if old is None:   # a data control: change one byte at the end of the file
        changed = data + b"\n"
    else:
        text = data.decode("utf-8")
        n = text.count(old)
        if n != 1:
            raise Undetermined(f"control anchor occurs {n} times in {rel}, expected exactly 1")
        changed = text.replace(old, new).encode("utf-8")
    if changed == data:
        raise Undetermined(f"control did not change {rel}")
    path.write_bytes(changed)
    if path.suffix == ".py":
        try:
            compile(changed, str(path), "exec")
        except SyntaxError as e:
            raise Undetermined(f"mutant of {rel} does not compile: {e}") from e


def run_controls(method: dict) -> list[dict]:
    out = []
    for desc, rel, old, new, must_fail in method["controls"]:
        with tempfile.TemporaryDirectory(prefix="nist-control-") as tmp:
            copy = Path(tmp) / method["folder"]
            skip = shutil.ignore_patterns("__pycache__", ".pytest_cache")
            shutil.copytree(ROOT / method["folder"], copy, ignore=skip)
            # verdictLedger/core/__init__.py puts the folder's PARENT on sys.path to import the
            # shared mcpcommon package, so the copy needs that sibling or it cannot start at all.
            # Measured 2026-12-14: without it both evidence-currency controls exited 1 at import
            # and were reported as "could not run", never reaching the planted defect.
            shutil.copytree(ROOT / "mcpcommon", Path(tmp) / "mcpcommon", ignore=skip)
            _plant(copy, rel, old, new)
            try:
                rows = method["check"](copy)
                red = [r["check"] for r in rows if not r["ok"]]
                outcome = None
            except Undetermined as e:
                red, outcome = [], f"could not run: {str(e).splitlines()[0]}"
        went_red = any(c.startswith(must_fail) for c in red)
        out.append({"control": desc, "must_fail": must_fail, "went_red": went_red,
                    "red_checks": red, "note": outcome})
    return out


def _cell(v) -> str:
    return "`" + json.dumps(v, ensure_ascii=False) + "`" if not isinstance(v, str) else v


def render(method: dict, rows, controls) -> str:
    out = [f"### NIST AI Metrology: {method['label']}", "",
           f"Reference implementation `{method['folder']}/`, run on its published demo data.", "",
           "| | check | expected | got |", "|---|---|---|---|"]
    for r in rows:
        out.append(f"| {'✅' if r['ok'] else '❌'} | {r['check']} | {_cell(r['expected'])} | {_cell(r['got'])} |")
    if controls is not None:
        out += ["", "**Planted-defect controls** (each must turn its check red):", "",
                "| | planted defect | must fail | checks that went red |", "|---|---|---|---|"]
        for c in controls:
            red = ", ".join(c["red_checks"]) or (c["note"] or "none")
            out.append(f"| {'✅' if c['went_red'] else '❌'} | {c['control']} | {c['must_fail']} | {red} |")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("method", choices=sorted(METHODS))
    ap.add_argument("--controls", action="store_true", help="also run the planted-defect controls")
    ap.add_argument("--summary", help="append the markdown report to this file")
    a = ap.parse_args(argv)
    # The report carries ✅/❌. A Windows runner's console is cp1252 and cannot encode them;
    # measured 2026-12-14, all three Windows jobs crashed printing a passing report.
    sys.stdout.reconfigure(encoding="utf-8")
    method = METHODS[a.method]
    try:
        rows = method["check"](ROOT / method["folder"])
        controls = run_controls(method) if a.controls else None
    except (Undetermined, OSError) as e:
        print(f"UNDETERMINED: {method['label']}: {e}", file=sys.stderr)
        if a.summary:
            append_line(a.summary, f"### NIST AI Metrology: {method['label']}\n\n⚠️ UNDETERMINED: {e}\n\n")
        return 3
    report = render(method, rows, controls)
    print(report)
    if a.summary:
        append_line(a.summary, report + "\n")
    failed = [r for r in rows if not r["ok"]]
    survived = [c for c in controls or [] if not c["went_red"]]
    return 1 if failed or survived else 0


if __name__ == "__main__":
    sys.exit(main())
