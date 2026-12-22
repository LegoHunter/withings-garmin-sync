import subprocess
import sys
from pathlib import Path

import pytest

from withings_scale_sync.locking import LockHeldError, exclusive_lock

HOLD_LOCK = """
import sys
from pathlib import Path
from withings_scale_sync.locking import exclusive_lock

with exclusive_lock(Path(sys.argv[1])):
    print("locked", flush=True)
    sys.stdin.read()
"""


def test_lock_creates_file_and_parent(tmp_path: Path) -> None:
    lock = tmp_path / "data" / ".lock"

    with exclusive_lock(lock):
        assert lock.exists()

    assert lock.exists()


def test_second_acquire_fails_immediately(tmp_path: Path) -> None:
    lock = tmp_path / ".lock"

    with exclusive_lock(lock), pytest.raises(LockHeldError), exclusive_lock(lock):
        pytest.fail("acquired a lock that was already held")


def test_lock_can_be_reacquired_after_release(tmp_path: Path) -> None:
    lock = tmp_path / ".lock"

    with exclusive_lock(lock):
        pass
    with exclusive_lock(lock):
        pass


def test_lock_is_released_when_the_block_raises(tmp_path: Path) -> None:
    lock = tmp_path / ".lock"

    with pytest.raises(RuntimeError), exclusive_lock(lock):
        raise RuntimeError("boom")

    with exclusive_lock(lock):
        pass


def test_lock_held_by_another_process(tmp_path: Path) -> None:
    lock = tmp_path / ".lock"
    holder = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", HOLD_LOCK, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "locked"

        with pytest.raises(LockHeldError), exclusive_lock(lock):
            pytest.fail("acquired a lock held by another process")
    finally:
        holder.communicate(input="", timeout=10)

    # A process that exits (or crashes) releases its lock.
    with exclusive_lock(lock):
        pass
