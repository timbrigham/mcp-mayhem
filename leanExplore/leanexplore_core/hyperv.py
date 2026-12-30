"""The Hyper-V VM that holds the LeanExplore container: state, start, stop, and HTTP to it.

⛔ THIS MODULE CAN SHUT DOWN A VM, SO IT ONLY TOUCHES ONE THAT SAYS IT IS OURS. The
host has VMs with other jobs (Tim, 2026-12-30: "they are dedicated purpose"). Every operation
re-reads the VM's Notes field and refuses unless it contains MARKER, so a wrong LEANEXPLORE_VM
is a refusal and not somebody else's machine being switched off.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from typing import Optional

from leanexplore_core.door import DoorError

MARKER = "leanexplore-backend"
_NAME = re.compile(r"[A-Za-z0-9_-]+")       # Get-VM -Name takes wildcards; a name must not
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never via a proxy

_GUARD = """$ErrorActionPreference = 'Stop'
$v = @(Get-VM -Name $env:LEANEXPLORE_VM)
if ($v.Count -ne 1) { throw "expected one VM, found $($v.Count)" }
$v = $v[0]
if ("$($v.Notes)" -notlike "*$env:LEANEXPLORE_MARKER*") { throw 'NOT-OURS' }
"""


class HyperVBackend:
    def __init__(self, name: str, url: str, request_timeout: float = 300.0):
        if not _NAME.fullmatch(name or ""):
            raise DoorError("config", "LEANEXPLORE_VM is %r" % name,
                            "LEANEXPLORE_VM names one VM using only letters, digits, - and _")
        if not (url or "").startswith("http://"):
            raise DoorError("config", "LEANEXPLORE_URL is %r" % url,
                            "LEANEXPLORE_URL is the http:// address of the service in the VM")
        self.name, self.url, self.request_timeout = name, url.rstrip("/"), request_timeout

    # -- the VM --------------------------------------------------------------------------------

    def _ps(self, action: str) -> str:
        env = dict(os.environ, LEANEXPLORE_VM=self.name, LEANEXPLORE_MARKER=MARKER)
        try:
            r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                _GUARD + action], capture_output=True, text=True, env=env,
                               timeout=330, stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise DoorError("unavailable", "Hyper-V did not answer: %s" % exc,
                            "Get-VM works for the account running this server") from exc
        if r.returncode != 0:
            err = (r.stderr or r.stdout).strip()
            if "NOT-OURS" in err:
                raise DoorError("config", "VM %r is not marked as the LeanExplore VM, so it was "
                                "left alone" % self.name,
                                "LEANEXPLORE_VM names the VM whose Notes contain %r" % MARKER)
            raise DoorError("unavailable", "Hyper-V refused: %s" % err[:400],
                            "the VM exists and this account may manage it")
        return r.stdout.strip()

    def state(self) -> str:
        return self._ps('"$($v.State)"')

    def start(self) -> None:
        self._ps("$v | Start-VM")

    def stop(self) -> None:
        """A clean guest shutdown. Not Save-VM: saving with a GPU partition attached is not
        documented to work, and a saved VM's GPU memory is exactly what must not linger."""
        self._ps("$v | Stop-VM -Force")

    def gpu_free_mb(self) -> Optional[int]:
        """Free memory on the HOST's card, or None when it cannot be told."""
        try:
            r = subprocess.run(["nvidia-smi", "--query-gpu=memory.free",
                                "--format=csv,noheader,nounits"], capture_output=True, text=True,
                               timeout=20, stdin=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return int(r.stdout.split()[0]) if r.returncode == 0 else None
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            return None

    # -- the service in it ---------------------------------------------------------------------

    def health(self) -> Optional[dict]:
        """None when nothing usable answers. A failure here is a state, not an error."""
        try:
            with _OPENER.open(self.url + "/health", timeout=5) as r:
                out = json.load(r)
            return out if isinstance(out, dict) else None
        except (OSError, ValueError):
            return None

    def post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(self.url + path, data=json.dumps(body).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        try:
            with _OPENER.open(req, timeout=self.request_timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as exc:
            raise DoorError("unavailable", "the LeanExplore service failed (HTTP %d): %s"
                            % (exc.code, exc.read(400).decode("utf-8", "replace")),
                            "the same call succeeds on retry; if not, read the container's log"
                            ) from exc
        except (OSError, ValueError) as exc:
            raise DoorError("unavailable", "the LeanExplore service did not answer: %s" % exc,
                            "a retry reaches the service; status() shows its state") from exc


class OcrService:
    """Ollama with one OCR model, in its own container in the same VM.

    ⛔ NEVER ON THE HOST INSTEAD, AND NOT STARTED WITHOUT ROOM ON THE CARD. A page takes seconds there,
    and the CPU is not a substitute, so a full card, or one that cannot be read, is a refusal."""

    name = "OCR"

    def __init__(self, url: str, gpu_needs_mb: int = 3600, request_timeout: float = 280.0):
        if not (url or "").startswith("http://"):
            raise DoorError("config", "LEANEXPLORE_OCR_URL is %r" % url,
                            "LEANEXPLORE_OCR_URL is the http:// address of the OCR service in the VM")
        # Measured 2026-12-30: 3,437 MB on the host, two runs, on Windows and in the VM alike.
        self.url, self.gpu_needs_mb = url.rstrip("/"), gpu_needs_mb
        self.request_timeout = request_timeout

    def _open(self, path: str, body: Optional[dict], timeout: float):
        # Ollama answers 403 unless it is addressed as localhost (its guard against web pages).
        return _OPENER.open(urllib.request.Request(
            self.url + path, None if body is None else json.dumps(body).encode("utf-8"),
            {"Content-Type": "application/json", "Host": "localhost"}), timeout=timeout)

    def _get(self, path: str) -> Optional[dict]:
        try:
            with self._open(path, None, 5) as r:
                out = json.load(r)
            return out if isinstance(out, dict) else None
        except (OSError, ValueError):
            return None

    def health(self) -> Optional[dict]:
        return {"ready": True} if (self._get("/api/tags") or {}).get("models") else None

    def check_room(self, gpu_free_mb) -> None:
        if (self._get("/api/ps") or {}).get("models"):
            return                              # loaded already, so its memory is counted as used
        free = gpu_free_mb()
        if free is None:
            raise DoorError("unavailable", "the card's free memory could not be read",
                            "nvidia-smi answers on the host")
        if free < self.gpu_needs_mb:
            raise DoorError("unavailable", "the card has %d MB free and the OCR model needs %d"
                            % (free, self.gpu_needs_mb),
                            "another program lets go of the card; search does so when idle")

    def post(self, path: str, body: Optional[dict]) -> tuple[int, dict]:
        """(HTTP status, answer). Ollama's own refusal of one page is an answer, not an outage."""
        try:
            with self._open(path, body, self.request_timeout) as r:
                return 200, json.load(r)
        except urllib.error.HTTPError as exc:
            return exc.code, {"error": exc.read(400).decode("utf-8", "replace")}
        except (OSError, ValueError) as exc:
            raise DoorError("unavailable", "the OCR service did not answer: %s" % exc,
                            "a retry reaches the service; status() shows its state") from exc
