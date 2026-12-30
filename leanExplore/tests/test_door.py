"""The front door against a stand-in VM: start on demand, one start for many callers, stop when
idle, never stop under a call, and pick the CPU when the card is full."""

from __future__ import annotations

import threading
import time

import pytest

from leanexplore_core.door import Door, DoorError


class FakeVM:
    name = "fake"

    def __init__(self, free=9000, boot_polls=2):
        self.vm, self.loaded, self.free = "Off", None, free
        self.boot_polls, self.polls = boot_polls, 0
        self.starts = self.stops = 0
        self.log, self.during, self.stop_error = [], None, None

    def state(self):
        return self.vm

    def start(self):
        self.starts += 1
        self.vm, self.polls, self.loaded = "Running", 0, None

    def stop(self):
        if self.stop_error:
            raise self.stop_error
        self.stops += 1
        self.vm, self.loaded = "Off", None

    def gpu_free_mb(self):
        return self.free

    def health(self):
        if self.vm != "Running":
            return None
        self.polls += 1
        if self.polls <= self.boot_polls:
            return None
        return {"ready": self.loaded is not None, "device": self.loaded,
                "data_version": "20260714_172516", "package_version": "1.3.0"}

    def post(self, path, body):
        assert self.vm == "Running", "a request reached a VM that is not running"
        self.log.append((path, body))
        if path == "/load":
            self.loaded = body["device"]
            return {}
        if self.during:
            self.during()
        return {"echo": body}


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


def make(vm, **kw):
    clock = Clock()
    return Door(vm, idle_seconds=600, start_timeout=60, clock=clock, sleep=clock.sleep, **kw), clock


def test_a_call_starts_the_vm_loads_on_the_gpu_and_is_answered():
    vm = FakeVM()
    door, _ = make(vm)
    assert door.call("/search", {"q": 1}) == {"echo": {"q": 1}}
    assert vm.starts == 1 and vm.log[0] == ("/load", {"device": "cuda"})
    assert door.identity["data_version"] == "20260714_172516"
    door.call("/search", {"q": 2})
    assert vm.starts == 1 and [p for p, _ in vm.log].count("/load") == 1


@pytest.mark.parametrize("free, device", [(4999, "cpu"), (5000, "cuda"), (None, "cuda")])
def test_a_full_card_puts_the_models_on_the_cpu(free, device):
    vm = FakeVM(free=free)
    door, _ = make(vm)
    door.call("/search", {})
    assert vm.loaded == device and door.status()["device"] == device
    assert door.status()["last_device_choice"]["gpu_free_mb"] == free


def test_it_stops_only_after_the_idle_period_and_starts_again_on_the_next_call():
    vm = FakeVM()
    door, clock = make(vm)
    door.call("/search", {})
    clock.now += 599
    assert door.stop_if_idle() is False and vm.vm == "Running"
    clock.now += 1
    assert door.stop_if_idle() is True and vm.vm == "Off"
    door.call("/search", {})
    assert vm.starts == 2 and vm.loaded == "cuda"


def test_it_never_stops_under_a_running_call():
    vm = FakeVM()
    door, clock = make(vm)
    seen = []

    def during():
        clock.now += 10_000
        seen.append(door.stop_if_idle())
    vm.during = during
    door.call("/search", {})
    assert seen == [False] and vm.stops == 0
    assert door.stop_if_idle() is False     # the idle period runs from the END of the call


def test_many_callers_share_one_start():
    vm = FakeVM(boot_polls=5)
    door = Door(vm, start_timeout=30, sleep=lambda s: time.sleep(0.01))
    out = []
    ts = [threading.Thread(target=lambda: out.append(door.call("/search", {}))) for _ in range(12)]
    [t.start() for t in ts]
    [t.join(20) for t in ts]
    assert len(out) == 12 and vm.starts == 1 and [p for p, _ in vm.log].count("/load") == 1


def test_a_vm_left_running_by_a_dead_front_door_is_stopped():
    vm = FakeVM()
    vm.start()
    door, clock = make(vm)
    clock.now += 600
    assert door.stop_if_idle() is True and vm.vm == "Off"


def test_a_backend_that_never_comes_up_is_a_refusal_not_a_hang():
    door, clock = make(FakeVM(boot_polls=10**9))
    with pytest.raises(DoorError) as e:
        door.call("/search", {})
    assert e.value.error_type == "unavailable" and e.value.satisfied_when
    assert 60 < clock.now < 70


def test_a_failed_stop_is_reported_and_retried():
    vm = FakeVM()
    door, clock = make(vm)
    door.call("/search", {})
    clock.now += 600
    vm.stop_error = DoorError("unavailable", "Hyper-V refused", "x")
    assert door.stop_if_idle() is False and "Hyper-V refused" in door.status()["last_stop_error"]
    vm.stop_error = None
    assert door.stop_if_idle() is True and door.status()["last_stop_error"] is None


def test_status_never_starts_the_vm():
    vm = FakeVM()
    door, _ = make(vm)
    s = door.status()
    assert s["vm_state"] == "Off" and s["ready"] is False and vm.starts == 0
