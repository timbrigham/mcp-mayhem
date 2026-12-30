"""The front door: start the backend when a call needs it, shut it down when nobody does.

Built 2026-12-30. LeanExplore is third-party code holding two language models. It runs in a
dedicated VM with a share of the GPU; this process holds no model and stays up, so sessions keep
one stable address. Shutting the VM down is what returns the GPU memory (and the VM's RAM): it does
not depend on the third-party code letting go of anything.
"""

from __future__ import annotations

import threading
import time
from collections import Counter
from typing import Any, Callable, Optional


class DoorError(Exception):
    """A deliberate refusal: what happened, and what would make the next attempt pass."""

    def __init__(self, error_type: str, what: str, satisfied_when: str):
        super().__init__(what)
        self.error_type = error_type
        self.satisfied_when = satisfied_when


class Door:
    """One VM shared by every caller. It holds the search service (`backend` itself, which is also
    the VM) and can hold others, such as OCR; a call on any of them keeps the VM up.

    `_life` serialises starting and stopping. A call is counted in flight BEFORE `_life` is
    released, so the idle check can never stop the VM between "it is up" and "the request
    was sent".
    """

    def __init__(self, backend: Any, idle_seconds: float = 600.0, start_timeout: float = 300.0,
                 gpu_needs_mb: int = 5000, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.backend = backend
        self.idle_seconds = idle_seconds
        self.start_timeout = start_timeout
        # Measured 2026-12-30: 3,854 MB peak allocated by torch, before the CUDA context itself.
        self.gpu_needs_mb = gpu_needs_mb
        self.last_device_choice: Optional[dict] = None
        self._clock, self._sleep = clock, sleep
        self._life = threading.Lock()
        self._count = threading.Lock()
        self._busy: Counter = Counter()         # calls in flight, per service
        # Process start counts as use: a VM left running by a front door that died is stopped
        # one idle period after the next one starts, instead of holding its memory forever.
        self._last_used = clock()
        self.identity: Optional[dict] = None
        self.last_start_seconds: Optional[float] = None
        self.last_stop_error: Optional[str] = None

    # -- calls ---------------------------------------------------------------------------------

    def call(self, path: str, body: Optional[dict], service: Any = None) -> Any:
        service = service or self.backend
        with self._life:
            self._ensure_up(service)
            if service is not self.backend:
                service.check_room(self.backend.gpu_free_mb)
            with self._count:
                self._busy[service] += 1
        try:
            return service.post(path, body)
        finally:
            with self._count:
                self._busy[service] -= 1
                self._last_used = self._clock()

    def _ready(self, service: Any, health: Optional[dict]) -> bool:
        if not (health and health.get("ready")):
            return False
        if service is self.backend:
            self.identity = health
        return True

    def _ensure_up(self, service: Any) -> None:
        if self._ready(service, service.health()):
            return
        if self._busy[service]:
            return      # busy, not dead: another call is being served, so just queue behind it
        began = self._clock()
        while True:
            state = self.backend.state()
            if state == "Off":
                self.backend.start()
            health = service.health()
            if service is self.backend and health and not health.get("ready"):
                # The service is up with no model loaded. Where they go is decided NOW, from what
                # the card has free on the HOST: the guest cannot be relied on to see Ollama.
                free = self.backend.gpu_free_mb()
                device = "cpu" if free is not None and free < self.gpu_needs_mb else "cuda"
                self.last_device_choice = {"asked_for": device, "gpu_free_mb": free,
                                           "gpu_needs_mb": self.gpu_needs_mb}
                self.backend.post("/load", {"device": device})
                health = self.backend.health()
            if self._ready(service, health):
                self.last_start_seconds = round(self._clock() - began, 1)
                return
            if self._clock() - began > self.start_timeout:
                raise DoorError(
                    "unavailable",
                    "the VM is %r but its %s service was not ready after %d s"
                    % (state, "search" if service is self.backend else service.name,
                       self.start_timeout),
                    "status() shows the backend ready; a retry waits for it again")
            self._sleep(1.0)

    # -- idle ----------------------------------------------------------------------------------

    def idle_for(self) -> float:
        with self._count:
            return 0.0 if self._busy.total() else self._clock() - self._last_used

    def stop_if_idle(self) -> bool:
        """Shut down after `idle_seconds` without a call. True when this call did it."""
        if self.idle_for() < self.idle_seconds:
            return False
        with self._life:
            if self.idle_for() < self.idle_seconds:     # a call got in while we waited
                return False
            try:
                if self.backend.state() != "Running":
                    self.last_stop_error = None
                    return False
                self.backend.stop()
                self.last_stop_error = None
                return True
            except DoorError as exc:
                self.last_stop_error = str(exc)      # served by status(); retried next pass
                return False

    def run_background(self, stop: threading.Event, every: float = 30.0) -> None:
        while not stop.wait(every):
            try:
                self.stop_if_idle()
            except Exception as exc:    # the loop must survive, or the GPU is never released
                self.last_stop_error = "%s: %s" % (type(exc).__name__, exc)

    # -- status --------------------------------------------------------------------------------

    def status(self, ocr: Any = None) -> dict:
        """Never starts the VM."""
        state = self.backend.state()
        health = self.backend.health() if state == "Running" else None
        if health and health.get("ready"):
            self.identity = health
        with self._count:
            inflight = self._busy.total()
        return {"vm": self.backend.name, "vm_state": state,
                "ready": bool(health and health.get("ready")), "in_flight": inflight,
                "ocr_ready": None if ocr is None else bool(state == "Running" and ocr.health()),
                "idle_seconds": round(self.idle_for()), "stops_after_seconds": self.idle_seconds,
                "device": (health or {}).get("device"),
                "last_device_choice": self.last_device_choice,
                "last_start_seconds": self.last_start_seconds,
                "last_stop_error": self.last_stop_error}
