"""Exclusive, non-blocking lock on the data directory (DESIGN.md §8).

Production runs on Linux and uses ``fcntl.flock``. Windows gets an equivalent ``msvcrt`` lock
so the code can be developed and tested there.
"""

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class LockHeldError(Exception):
    """Another process holds the lock. For ``run`` this is not an error: log and exit 0."""


if sys.platform == "win32":  # pragma: no cover - exercised only on Windows
    import msvcrt

    def _acquire(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _release(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - exercised only on POSIX
    import fcntl

    def _acquire(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _release(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` for the duration of the block.

    Raises ``LockHeldError`` immediately if the lock is already held. The lock file is left in
    place afterwards; deleting it would let two processes lock different inodes.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            _acquire(fd)
        except OSError as exc:
            raise LockHeldError(f"{path} is locked by another process") from exc
        try:
            yield
        finally:
            _release(fd)
    finally:
        os.close(fd)
