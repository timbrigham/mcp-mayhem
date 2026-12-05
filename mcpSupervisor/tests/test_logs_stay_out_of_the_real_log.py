"""A test's log lines land in its own directory, and the real supervisor.log does not change.

⚠ The REAL log is appended to by the running supervisor every 30 s poll, so its size is not a
stable control. The check is on CONTENT: a unique marker this test writes must appear in the
private log and nowhere in the real one.
"""

import subprocess
import uuid
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "McpSupervisor.psm1"
REAL_LOG = Path(__file__).resolve().parents[1] / "logs" / "supervisor.log"


def test_a_test_log_line_never_reaches_the_real_log(_private_supervisor_log):
    marker = f"test-log-guard {uuid.uuid4().hex}"
    script = (f"$ErrorActionPreference='Stop'; Import-Module '{MODULE}' -Force; "
              f"Write-McpLog -Level 'ERROR' -Message '{marker}'")
    proc = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    private = _private_supervisor_log / "supervisor.log"
    assert private.exists() and marker in private.read_text(encoding="utf-8")
    if REAL_LOG.exists():
        assert marker not in REAL_LOG.read_text(encoding="utf-8", errors="replace")
