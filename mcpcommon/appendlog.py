"""The ONE way any server in this fleet appends a line to a file.

⛔⛔ WHY THIS EXISTS. Measured 2026-11-11 14:32:09 UTC on gitRobot: two `ledger_subjects` calls
2 ms apart each opened `git_ops.jsonl` in append mode and wrote at the SAME end offset. On Windows,
append mode is seek-to-end-then-write, which is not atomic across separate handles. The 850-byte
row overwrote the 854-byte row and left that row's last 4 bytes, `}}\\r\\n`, as a line of its own.
One audit row was lost, and every full read of the log raised `JSONDecodeError` until the fragment
was removed by hand (#sudo, Tim, same day).

The servers run sync tool handlers on a thread pool (`anyio.to_thread`), so ANY handler that
appends can overlap any other. gitRobot's `tool_calls.jsonl` writer already had a lock. Its audit
log, one file over and the more important of the two, did not. A per-site lock is a rule with one
copy per site, and the copy that was missing is the one that broke. So the lock lives HERE, once,
and `verdictLedger/tests/test_one_append_path.py` fails when any server appends some other way.

SCOPE: one lock per resolved path, per PROCESS. Tim, 2026-11-11: every writer of these files is
inside its own server process, so a cross-process lock is not needed. If that ever stops being
true, this is the one place to change. ⚠ It stopped being true for the verdict ledger on
2026-11-25 (signApprove), so `cross_process_lock` below now exists and `Store.append` holds it.
Every other file keeps the per-process lock alone.

Bytes, not text: the caller's line is written exactly as given, so no platform newline translation
happens here (text mode on Windows had been turning `\\n` into `\\r\\n` in some logs and not
others).
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def lock_for(path: str | os.PathLike) -> threading.Lock:
    """The process-wide lock for this file. Exposed for callers that must hold it across a
    read-then-append (e.g. a header written only if absent); otherwise use `append_line`."""
    key = os.path.normcase(str(Path(path).resolve()))
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def append_line(path: str | os.PathLike, line: str | bytes, *, fsync: bool = False,
                _locked: bool = False) -> None:
    """Append `line` to `path` as one write, under the file's lock.

    `line` must already end with its newline; it is written byte-for-byte. `fsync=True` for
    files whose durability is the product (the verdict ledger). `_locked=True` only when the
    caller already holds `lock_for(path)`.
    """
    data = line.encode("utf-8") if isinstance(line, str) else line
    p = Path(path)
    if _locked:
        _write(p, data, fsync)
        return
    with lock_for(p):
        _write(p, data, fsync)


class LockTimeout(Exception):
    """`cross_process_lock` did not acquire within its timeout. The caller types it: a store
    maps it to its own `Unavailable`, because only the caller knows what a wedged writer means."""


@contextlib.contextmanager
def cross_process_lock(path: str | os.PathLike, timeout: float):
    """Hold an OS-level lock on `<path>.lock` for the duration, across PROCESSES.

    ⛔⛔ WHY THIS NOW EXISTS, AND IT IS THE CHANGE THE MODULE BANNER ABOVE RESERVED FOR ITSELF.
    Tim ruled 2026-11-11 that one process-wide lock per file was enough *because every writer
    of these files is inside its own server process*. On 2026-11-25 he approved signApprove
    (:8015): a SECOND process that appends human signatures to the verdict ledger, and chose
    this lock over routing its writes through :8011. So that premise stopped holding for the
    ledger stream, and this is the one place the banner said to change. ⚠ `core.cli append`
    was already a second writer process and nothing serialised it either; this covers it too.

    ⚠ IT IS A SIDECAR FILE, NEVER THE DATA FILE. Locking a byte of the stream itself would
    collide with readers on Windows (`msvcrt.locking` is mandatory there), and a reader that
    hits a locked region gets an `OSError`, not a wait.

    Polls rather than blocking so the timeout is honoured on both platforms; contention here is
    a human-paced approval against an agent-paced append, so a 20 ms poll costs nothing.
    """
    lock_path = Path(str(path) + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    deadline = time.monotonic() + max(0.0, timeout)
    try:
        while True:
            try:
                _os_lock(fd)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"{lock_path} held by another process for {timeout:.0f}s")
                time.sleep(0.02)
        try:
            yield
        finally:
            _os_unlock(fd)
    finally:
        os.close(fd)


if os.name == "nt":
    import msvcrt

    def _os_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _os_unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _os_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _os_unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


def _write(p: Path, data: bytes, fsync: bool) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "ab") as fh:  # appendlog: the one sanctioned append
        fh.write(data)
        if fsync:
            fh.flush()
            os.fsync(fh.fileno())
