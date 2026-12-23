"""Health checks go on while a side job or a backup runs, however long it takes.

Measured 2026-12-23: both ran inside the poll loop, and on a saturated disk no server was checked
from 20:01:37 to 20:29:16 UTC. This runs the REAL loop from a private copy, against a server that
is this test's own HTTP listener, and counts the probes that arrive while a job is held open.
"""
import http.server
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.skipif(shutil.which("powershell") is None,
                                reason="Windows PowerShell is required")

JOB = """import json, pathlib, sys, time
d = pathlib.Path(sys.argv[1]); kind = sys.argv[2]
with open(d / 'runs.txt', 'a') as f: f.write(kind + ' start\\n')
end = time.time() + 60
while (d / 'hold').exists() and time.time() < end: time.sleep(0.1)
with open(d / 'runs.txt', 'a') as f: f.write(kind + ' end\\n')
print(json.dumps({'records': 0}))
"""


@pytest.fixture
def loop(tmp_path):
    probes = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            probes.append(time.time())
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = tmp_path / "sup"
    root.mkdir()
    for n in ("McpSupervisor.psm1", "Supervise-Mcp.ps1", "Maintain-Mcp.ps1"):
        shutil.copy(SRC / n, root / n)
    (tmp_path / "job.py").write_text(JOB, encoding="utf-8")
    (tmp_path / "hold").write_text("")
    job = lambda kind: {"args": [str(tmp_path / "job.py"), str(tmp_path), kind]}  # noqa: E731
    (tmp_path / "data" / ".git").mkdir(parents=True)     # reached only after the export, which fails
    (root / "mcp-servers.json").write_text(json.dumps({
        "pollSeconds": 1, "backupMinutes": 0.05, "backupRepo": str(tmp_path / "data"),
        "servers": [{"name": "fake", "kind": "direct", "host": "127.0.0.1",
                     "port": srv.server_address[1], "healthPath": "/",
                     "identity": {"processName": "python*", "cmdlineMatch": "never-matches-xyz"},
                     "start": {"exe": sys.executable, "args": [], "workingDir": str(tmp_path)},
                     "sideJob": job("side"), "backupExport": job("backup")}]}), encoding="utf-8")
    proc = subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                             "Bypass", "-File", str(root / "Supervise-Mcp.ps1")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def runs():
        f = tmp_path / "runs.txt"
        return f.read_text().splitlines() if f.exists() else []

    yield probes, runs, tmp_path / "hold"
    (tmp_path / "hold").unlink(missing_ok=True)
    proc.kill()
    proc.wait(10)
    srv.shutdown()
    time.sleep(3)                                        # let a last maintenance pass finish


def _until(cond, seconds, what):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return
        time.sleep(0.1)
    raise AssertionError(what)


def test_probes_continue_while_a_job_is_held_open_and_due_work_still_runs(loop):
    probes, runs, hold = loop
    _until(lambda: runs(), 40, "no side job ever started")
    held_at = len(probes)
    _until(lambda: len(probes) >= held_at + 5, 30, "health checks stopped while a job was running")
    assert runs() == ["side start"], "a second pass started beside the first"
    hold.unlink()
    _until(lambda: "backup end" in runs(), 40, "the backup that fell due meanwhile never ran")
    lines = runs()
    for a, b in zip(lines[::2], lines[1::2]):            # strictly one job at a time
        assert (a.split()[1], b.split()[1]) == ("start", "end") and a.split()[0] == b.split()[0], lines


def test_only_one_pass_holds_the_mutex(tmp_path):
    (tmp_path / "hold").write_text("")
    (tmp_path / "job.py").write_text(JOB, encoding="utf-8")
    m = tmp_path / "m.json"
    m.write_text(json.dumps({"servers": [{
        "name": "fake", "start": {"exe": sys.executable, "workingDir": str(tmp_path)},
        "sideJob": {"args": [str(tmp_path / "job.py"), str(tmp_path), "side"]}}]}), encoding="utf-8")
    cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command",
           f"Import-Module '{SRC / 'McpSupervisor.psm1'}' -Force; $m = Get-Content -Raw '{m}' | "
           f"ConvertFrom-Json; Invoke-McpMaintenance -Manifest $m -Tick 1 -SideJobs"]
    first = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    _until(lambda: (tmp_path / "runs.txt").exists(), 40, "the first pass never started")
    second = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert second.stdout.strip().endswith("False"), second.stdout + second.stderr
    (tmp_path / "hold").unlink()
    assert first.communicate(timeout=60)[0].strip().endswith("True")
    assert (tmp_path / "runs.txt").read_text().split("\n")[:2] == ["side start", "side end"]
