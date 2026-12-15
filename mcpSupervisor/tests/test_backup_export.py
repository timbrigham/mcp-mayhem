"""Invoke-McpBackup runs each server's `backupExport` first, and a failed export commits NOTHING.

⭐ 2026-12-04: verdictLedger's truth moved into SQLite; the backup carries its byte-verified JSONL
export. Tim's condition for the migration: "validated backups at every step". So the export runs
with the server's own env before every backup, a refused export stops the backup loudly (rather
than pushing the previous export and reporting success), and what is committed must hash to
exactly what the export verified.

These run the real module under Windows PowerShell 5.1 and the real verdictLedger CLI.
"""

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MODULE = ROOT / "mcpSupervisor" / "McpSupervisor.psm1"
LEDGER = ROOT / "verdictLedger"
pytestmark = pytest.mark.skipif(shutil.which("powershell") is None,
                                reason="Windows PowerShell is required")

sys.path.insert(0, str(LEDGER))
from core import schema, sqlstore  # noqa: E402


def _ps(script: str) -> str:
    full = f"$ErrorActionPreference='Stop'; Import-Module '{MODULE}' -Force; {script}"
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", full],
                          capture_output=True, text=True, encoding="utf-8", errors="replace")
    assert proc.returncode == 0, proc.stderr[-1500:]
    return proc.stdout


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True,
                          check=True).stdout


def _setup(tmp_path, n=5):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repo = tmp_path / "local"
    (repo / "verdictLedger").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    (repo / ".gitignore").write_text("*.sqlite3\n*.sqlite3-wal\n*.sqlite3-shm\n", encoding="utf-8")
    data = repo / "verdictLedger" / "records.jsonl"
    db = Path(str(data) + ".sqlite3")
    sqlstore.create(db)
    c = sqlstore.connect(db)
    c.execute("BEGIN IMMEDIATE")
    for i in range(n):
        r = {"id": f"s@b{i}#0", "step": "s", "basis": {"value": f"b{i}"}, "revision": 0,
             "subjects": [{"path": "a.md", "git_blob_id": "%040x" % i}]}
        sqlstore.insert_record(c, r, schema.serialise(r) + "\n")
    c.execute("COMMIT")
    c.close()
    manifest = {"servers": [{
        "name": "verdictLedger",
        "start": {"exe": sys.executable, "args": ["-m", "ledger_server.server"],
                  "workingDir": str(LEDGER),
                  "env": {"ZPLEDGER_DATA": str(data), "ZPLEDGER_BACKEND": "sqlite",
                          "ZPLOG_ENABLED": "0"}},
        "backupExport": {"args": ["-m", "core.cli", "db-mirror", "--verify"]},
        "sideJob": {"args": ["-m", "core.cli", "db-mirror"], "everyTicks": 2}}]}
    mpath = tmp_path / "manifest.json"
    mpath.write_text(json.dumps(manifest), encoding="utf-8")
    return repo, data, db, mpath


def _backup(repo, mpath):
    _ps(f"$m = Get-Content -Raw '{mpath}' | ConvertFrom-Json; "
        f"$null = Invoke-McpBackup -RepoPath '{repo}' -Reason test -Manifest $m")
    return json.loads((repo / "last-backup.json").read_text(encoding="utf-8-sig"))


def test_backup_exports_first_and_records_the_verified_hash(tmp_path):
    repo, data, db, mpath = _setup(tmp_path)
    res = _backup(repo, mpath)
    assert res["committed"] and res["pushed"] and not res["error"], res
    sha = hashlib.sha256(data.read_bytes()).hexdigest()
    assert res["exports"] == [{"name": "verdictLedger", "records": 5, "sha256": sha}]
    assert len(data.read_bytes().splitlines()) == 5
    tracked = _git(repo, "ls-files").split()
    assert "verdictLedger/records.jsonl" in tracked
    assert not any(t.endswith(".sqlite3") for t in tracked)          # the binary never goes to git


def test_a_failed_export_commits_nothing(tmp_path):
    repo, data, db, mpath = _setup(tmp_path)
    _backup(repo, mpath)
    before = _git(repo, "rev-list", "--count", "HEAD")
    (repo / "verdictLedger" / "other.jsonl").write_text("{}\n", encoding="utf-8")   # a real change
    db.rename(db.with_name("moved-aside"))
    res = _backup(repo, mpath)
    assert not res["committed"] and not res["pushed"]
    assert "export before backup failed" in res["error"] and "NOTHING committed" in res["error"]
    assert _git(repo, "rev-list", "--count", "HEAD") == before


def test_a_tampered_database_stops_the_backup_and_keeps_the_last_export(tmp_path):
    repo, data, db, mpath = _setup(tmp_path)
    _backup(repo, mpath)
    good = data.read_bytes()
    c = sqlite3.connect(str(db))
    c.execute("DROP TRIGGER records_no_content_update")
    c.execute("""UPDATE records SET body = '{"id":"s@b1#0","step":"s"}' WHERE seq = 2""")
    c.commit()
    c.close()
    res = _backup(repo, mpath)
    assert not res["committed"] and "line 2" in res["error"], res
    assert data.read_bytes() == good


def test_an_export_whose_bytes_differ_from_its_report_commits_nothing(tmp_path):
    """The call-site check: what is committed must hash to what the export reported verifying."""
    repo, data, db, mpath = _setup(tmp_path)
    liar = tmp_path / "liar.py"
    liar.write_text(
        "import json, sys\n"
        f"open(r'{data}', 'wb').write(b'{{}}\\n')\n"
        f"print(json.dumps({{'sha256': '{'0' * 64}', 'dest': r'{data}', 'records': 1}}))\n",
        encoding="utf-8")
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["servers"][0]["backupExport"]["args"] = [str(liar)]
    mpath.write_text(json.dumps(m), encoding="utf-8")
    res = _backup(repo, mpath)
    assert not res["committed"] and "not the verified export" in res["error"], res
    assert _git(repo, "rev-list", "--all", "--count").strip() == "0"


def test_carried_hash_must_equal_the_export(tmp_path):
    f = tmp_path / "records.jsonl"
    f.write_bytes(b'{"a":1}\n')
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    out = _ps(f"Test-McpExportCarried -Dest '{f}' -Sha256 '{sha}'; "
              f"Test-McpExportCarried -Dest '{f}' -Sha256 '{'0' * 64}'")
    assert out.split() == ["True", "False"]
    parts = tmp_path / "records.jsonl.parts"
    parts.mkdir()
    (parts / "manifest.json").write_text(json.dumps({"sha256": "1" * 64}), encoding="utf-8")
    out = _ps(f"Test-McpExportCarried -Dest '{f}' -Sha256 '{sha}'; "
              f"Test-McpExportCarried -Dest '{f}' -Sha256 '{'1' * 64}'")
    assert out.split() == ["False", "True"]                          # parts manifest wins


def test_side_job_keeps_the_mirror_current_on_its_own_ticks(tmp_path):
    """The mirror is written by a separate process on the supervisor's schedule, never by a
    server's write path."""
    repo, data, db, mpath = _setup(tmp_path)
    run = (f"$m = Get-Content -Raw '{mpath}' | ConvertFrom-Json; "
           f"Invoke-McpSideJobs -Manifest $m -Tick {{}}")
    _ps(run.format(1))                                     # not due (everyTicks 2)
    assert not data.exists()
    _ps(run.format(2))
    assert len(data.read_bytes().splitlines()) == 5
    c = sqlstore.connect(db)
    c.execute("BEGIN IMMEDIATE")
    r = {"id": "s@b9#0", "step": "s", "basis": {"value": "b9"}, "revision": 0}
    sqlstore.insert_record(c, r, schema.serialise(r) + "\n")
    c.execute("COMMIT")
    c.close()
    _ps(run.format(4))
    lines = data.read_bytes().splitlines()
    assert len(lines) == 6 and json.loads(lines[-1])["id"] == "s@b9#0"


def test_no_streams_backs_up_a_config_repo_without_touching_its_large_jsonl(tmp_path):
    """2026-12-15: ~/.claude joined the backup as an extra repo. Its projects/ hold gigabytes of
    session transcripts, and the stream steps would scan every *.jsonl and SPLIT those over 50 MB
    into .parts/ folders while appending to .gitignore. -NoStreams must skip both."""
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    repo = tmp_path / "cfg"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    gitignore = "/big/\n"
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    (repo / "big").mkdir()
    big = repo / "big" / "transcript.jsonl"
    big.write_bytes(b'{"x": 1}\n' * (60 * 1024 * 1024 // 9))      # over the 50 MB split threshold
    (repo / "notes.md").write_text("memory\n", encoding="utf-8")

    out = _ps(f"(Invoke-McpBackup -RepoPath '{repo}' -Reason test -NoStreams) | ConvertTo-Json -Compress")
    result = json.loads(out[out.index("{"):])

    assert result["committed"] and result["pushed"], result
    assert not (repo / "big" / "transcript.jsonl.parts").exists()
    assert (repo / ".gitignore").read_text(encoding="utf-8") == gitignore
    assert "notes.md" in _git(remote, "ls-tree", "-r", "--name-only", "HEAD")
