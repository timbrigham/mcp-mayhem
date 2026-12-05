"""Every supervisor test logs to its own temporary directory, never to the real supervisor.log.

Measured 2026-12-04: the backup-export tests' deliberate failures wrote ERROR lines such as
"export before backup failed - NOTHING committed" into mcpSupervisor/logs/supervisor.log, where
they read exactly like production failures. They showed up again the same evening while the live
log was being checked during a cutover. The module honours MCP_SUPERVISOR_LOGDIR, and every
PowerShell subprocess these tests start inherits it from here.
"""

import pytest


@pytest.fixture(autouse=True)
def _private_supervisor_log(tmp_path, monkeypatch):
    log_dir = tmp_path / "supervisor-logs"
    monkeypatch.setenv("MCP_SUPERVISOR_LOGDIR", str(log_dir))
    return log_dir
