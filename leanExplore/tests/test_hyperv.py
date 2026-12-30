"""Only the VM marked as ours may be touched, and a bad config is refused before anything runs."""

from __future__ import annotations

import subprocess

import pytest

from leanexplore_core import hyperv
from leanexplore_core.door import DoorError

URL = "http://x.example:8080"


@pytest.mark.parametrize("name", ["", "*", "lmm-*", "a b", "x;Stop-VM", None])
def test_a_vm_name_that_could_match_another_vm_is_refused(name):
    with pytest.raises(DoorError) as e:
        hyperv.HyperVBackend(name, URL)
    assert e.value.error_type == "config"


@pytest.mark.parametrize("op", ["state", "start", "stop"])
def test_the_real_guard_leaves_an_unmarked_vm_alone(op, monkeypatch):
    """Runs the real script in real PowerShell with the Hyper-V commands replaced by functions."""
    real, acted = subprocess.run, []

    def run(cmd, **kw):
        fake = ("function Get-VM { [pscustomobject]@{Name='v';State='Running';Notes=$env:T_NOTES} }\n"
                "function Start-VM { process { 'ACTED' } }\n"
                "function Stop-VM { param([switch]$Force) process { 'ACTED' } }\n")
        r = real(cmd[:-1] + [fake + cmd[-1]], **kw)
        acted.append("ACTED" in r.stdout or "Running" in r.stdout)
        return r
    monkeypatch.setattr(hyperv.subprocess, "run", run)
    b = hyperv.HyperVBackend("v", URL)

    monkeypatch.setenv("T_NOTES", "someone else's build machine")
    with pytest.raises(DoorError, match="left alone"):
        getattr(b, op)()
    monkeypatch.setenv("T_NOTES", "role: leanexplore-backend")
    getattr(b, op)()
    assert acted == [False, True]       # the second half proves the stand-in can act at all


def test_nothing_listening_is_none_not_an_error():
    assert hyperv.HyperVBackend("v", "http://127.0.0.1:9").health() is None
