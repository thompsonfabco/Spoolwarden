"""Ending work for want of progress, never for its length (F60, F113).

``Clock`` says how long one sign of work has stayed the same; ``enterprise/store/restore/stall.py`` watches the database
steps with it. Every change also asks systemd for more time (``beat``), so a unit's own limit does not end work that
moves. ``while_working`` does the same for work that has no watch of its own, by the bytes its processes read and write,
and ``wait`` ends a child process that stands still."""
from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

LIMIT_S = 300.0  # longest a step may make no progress before it is ended
_STEP_BYTES = 16 * 1024 * 1024  # bytes read or written that count as progress: above what watching itself reads
_PROC = Path("/proc")  # where the kernel says what each process has read and written


def beat() -> None:
    """Ask systemd to give this unit ``LIMIT_S`` more, where it listens (NotifyAccess=). Nothing anywhere else."""
    where = os.environ.get("NOTIFY_SOCKET", "")  # the unit's notify socket; "@" begins an abstract name
    if not where or not hasattr(socket, "AF_UNIX"):
        return
    address = "\0" + where[1:] if where.startswith("@") else where  # the name as the socket call takes it
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.sendto(f"EXTEND_TIMEOUT_USEC={int(LIMIT_S * 1_000_000)}".encode(), address)


class Clock:
    """How long one mark has stayed the same."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.mark: object = None  # the last thing seen
        self.since = time.monotonic()  # when it was first seen

    def stalled(self, mark: object, limit: float | None = None) -> bool:
        if mark != self.mark:
            self.mark, self.since = mark, time.monotonic()
            beat()
        return time.monotonic() - self.since >= (LIMIT_S if limit is None else limit)


def poll_s() -> float:
    return min(1.0, LIMIT_S / 10)


def io_bytes(file: Path) -> int:
    """The bytes read and written that the kernel's ``io`` file says; 0 when it cannot be read."""
    try:
        said = dict(line.split(": ") for line in file.read_text().splitlines())
        return int(said["rchar"]) + int(said["wchar"])
    except (OSError, ValueError, KeyError):
        return 0


def _tree_bytes(skip: int) -> int:
    """The bytes read and written by this process, without its thread ``skip``, and by every process below it."""
    total = 0  # bytes so far
    todo = [os.getpid()]  # processes still to look at
    while todo:
        pid = todo.pop()
        with contextlib.suppress(OSError, ValueError):
            tasks = list((_PROC / str(pid) / "task").iterdir())  # one folder per thread
            for task in tasks:
                todo += [int(child) for child in (task / "children").read_text().split()]
            if pid == os.getpid():
                total += sum(io_bytes(task / "io") for task in tasks if int(task.name) != skip)
            else:
                total += io_bytes(_PROC / str(pid) / "io")
    return total


@contextlib.contextmanager
def while_working(moved: Callable[[], object] | None = None) -> Iterator[None]:
    """While the block runs, ``beat`` and call ``moved`` each time this process and those below it have read or written
    another ``_STEP_BYTES``. It ends nothing itself: the unit's limit does, once the beats stop."""
    stop = threading.Event()  # set when the block is over

    def watch() -> None:
        own = threading.get_native_id()  # this thread's reading of /proc is not the work
        last = _tree_bytes(own) // _STEP_BYTES  # the step counted at the last look
        while not stop.wait(min(5.0, LIMIT_S / 10)):
            now = _tree_bytes(own) // _STEP_BYTES
            if now == last:
                continue
            last = now
            beat()
            if moved is not None:
                with contextlib.suppress(Exception):
                    moved()

    thread = threading.Thread(target=watch, daemon=True)  # the watcher
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def wait(child: subprocess.Popen, marks: Callable[[], object]) -> str | bytes | None:
    """``child``'s error output once it has ended, however long that takes, while ``marks()`` keeps changing; raise
    ``subprocess.TimeoutExpired`` when it has stood still for ``LIMIT_S``. The caller kills the child."""
    clock = Clock()  # how long the child has stood still
    while True:
        try:
            return child.communicate(timeout=poll_s())[1]
        except subprocess.TimeoutExpired:
            if clock.stalled(marks()):
                raise subprocess.TimeoutExpired(child.args, LIMIT_S) from None
