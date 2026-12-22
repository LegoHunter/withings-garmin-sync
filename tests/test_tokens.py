import json
import os
import stat
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from withings_scale_sync.tokens import (
    JsonTokenStore,
    TokenStoreError,
    WithingsTokens,
    WithingsTokenStore,
    write_atomic,
)

EXPIRES = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
OLD = WithingsTokens("access-old", "refresh-old", EXPIRES, userid="42", scope="user.metrics")
NEW = WithingsTokens("access-new", "refresh-new", EXPIRES + timedelta(hours=3), userid="42")

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


def leftovers(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def test_load_returns_none_when_nothing_saved(tmp_path: Path) -> None:
    store = WithingsTokenStore(tmp_path / "withings" / "tokens.json")

    assert store.load() is None


def test_save_then_load_round_trips(tmp_path: Path) -> None:
    store = WithingsTokenStore(tmp_path / "withings" / "tokens.json")

    store.save(OLD)

    assert store.load() == OLD
    assert leftovers(store.path.parent) == []


def test_save_keeps_previous_version_but_never_loads_it(tmp_path: Path) -> None:
    store = WithingsTokenStore(tmp_path / "tokens.json")
    previous = tmp_path / "tokens.json.prev"

    store.save(OLD)
    assert not previous.exists()
    store.save(NEW)

    assert store.load() == NEW
    assert json.loads(previous.read_text())["refresh_token"] == "refresh-old"

    store.path.unlink()
    assert store.load() is None


def test_crash_before_replace_leaves_original_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = WithingsTokenStore(tmp_path / "tokens.json")
    store.save(OLD)
    original = store.path.read_bytes()

    def crash(src: object, dst: object) -> None:
        raise OSError("simulated crash between temp write and replace")

    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError, match="simulated crash"):
        store.save(NEW)
    monkeypatch.undo()

    assert store.path.read_bytes() == original
    assert store.load() == OLD
    assert leftovers(tmp_path) == []


def test_crash_while_writing_temp_file_leaves_original_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "tokens.json"
    write_atomic(target, b"original")

    def crash(fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", crash)
    with pytest.raises(OSError, match="disk full"):
        write_atomic(target, b"replacement")
    monkeypatch.undo()

    assert target.read_bytes() == b"original"
    assert leftovers(tmp_path) == []


@posix_only
def test_file_and_directory_permissions(tmp_path: Path) -> None:
    store = WithingsTokenStore(tmp_path / "withings" / "tokens.json")

    store.save(OLD)
    store.save(NEW)

    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "withings" / "tokens.json.prev").stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700


@posix_only
def test_permissions_do_not_depend_on_umask(tmp_path: Path) -> None:
    previous = os.umask(0)
    try:
        write_atomic(tmp_path / "withings" / "tokens.json", b"{}")
    finally:
        os.umask(previous)

    assert stat.S_IMODE((tmp_path / "withings" / "tokens.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "withings").stat().st_mode) == 0o700


@pytest.mark.parametrize("content", ["", "{not json", "[1, 2]", '"text"'])
def test_corrupt_file_fails_loudly(tmp_path: Path, content: str) -> None:
    path = tmp_path / "tokens.json"
    path.write_text(content)

    with pytest.raises(TokenStoreError):
        JsonTokenStore(path).load()


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"access_token": "a", "refresh_token": "r"},
        {"access_token": "a", "refresh_token": "r", "expires_at": "soon"},
        {"access_token": "a", "refresh_token": "r", "expires_at": "2026-07-01T12:00:00"},
        {"access_token": "", "refresh_token": "r", "expires_at": "2026-07-01T12:00:00+00:00"},
        {"access_token": "a", "refresh_token": None, "expires_at": "2026-07-01T12:00:00+00:00"},
    ],
)
def test_incomplete_document_fails_without_leaking_tokens(
    tmp_path: Path, document: dict[str, object]
) -> None:
    path = tmp_path / "tokens.json"
    path.write_text(json.dumps(document | {"note": "super-secret-value"}))

    with pytest.raises(TokenStoreError) as excinfo:
        WithingsTokenStore(path).load()

    assert "super-secret-value" not in str(excinfo.value)


def test_expires_within() -> None:
    margin = timedelta(minutes=5)

    assert not OLD.expires_within(EXPIRES - timedelta(minutes=6), margin)
    assert OLD.expires_within(EXPIRES - timedelta(minutes=5), margin)
    assert OLD.expires_within(EXPIRES + timedelta(hours=1), margin)


def test_naive_expiry_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        WithingsTokens("a", "r", datetime(2026, 7, 1, 12, 0))  # noqa: DTZ001


def test_repr_does_not_expose_tokens() -> None:
    assert "access-old" not in repr(OLD)
    assert "refresh-old" not in repr(OLD)
