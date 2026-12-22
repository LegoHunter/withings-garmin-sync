import sqlite3
import stat
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from withings_scale_sync.ledger import MIGRATIONS, Ledger, LedgerError
from withings_scale_sync.models import SkipReason, SyncStatus, WeighIn

NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
FULL = WeighIn(
    grpid=1001,
    measured_at=datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
    weight_kg=75.75,
    fat_ratio_pct=18.5,
    fat_mass_kg=14.01,
    fat_free_mass_kg=61.74,
    muscle_mass_kg=58.6,
    bone_mass_kg=3.1,
    hydration_kg=42.2,
    visceral_fat_index=4.0,
    source_attrib=0,
)
WEIGHT_ONLY = WeighIn(
    grpid=1002, measured_at=datetime(2026, 7, 2, 11, 30, tzinfo=UTC), weight_kg=75.5
)


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    with Ledger(tmp_path / "data" / "withings-scale-sync.db") as opened:
        yield opened


def test_new_ledger_is_migrated_to_the_latest_version(ledger: Ledger) -> None:
    assert ledger.schema_version == len(MIGRATIONS)
    assert ledger.cursor is None
    assert ledger.last_run_at is None
    assert ledger.last_success_at is None
    assert ledger.counts_by_status() == dict.fromkeys(SyncStatus, 0)


def test_ledger_uses_wal_mode(tmp_path: Path) -> None:
    path = tmp_path / "withings-scale-sync.db"
    Ledger(path).close()

    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_ledger_file_is_private(tmp_path: Path) -> None:
    path = tmp_path / "withings-scale-sync.db"
    Ledger(path).close()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_reopening_keeps_data_and_does_not_rerun_migrations(tmp_path: Path) -> None:
    path = tmp_path / "withings-scale-sync.db"
    with Ledger(path) as first:
        first.record_synced(FULL, NOW)
        first.advance_cursor(1_780_000_000)

    with Ledger(path) as second:
        assert second.schema_version == len(MIGRATIONS)
        assert second.is_synced(FULL.grpid)
        assert second.cursor == 1_780_000_000


def test_ledger_from_a_newer_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "withings-scale-sync.db"
    Ledger(path).close()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_version SET version = 999")
    conn.commit()
    conn.close()

    with pytest.raises(LedgerError, match="schema version 999"):
        Ledger(path)


def test_failed_migration_rolls_back_completely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "withings-scale-sync.db"
    broken = (*MIGRATIONS, ("CREATE TABLE extra (id INTEGER)", "THIS IS NOT SQL"))
    Ledger(path).close()

    monkeypatch.setattr("withings_scale_sync.ledger.MIGRATIONS", broken)
    with pytest.raises(sqlite3.OperationalError):
        Ledger(path)
    monkeypatch.undo()

    with Ledger(path) as ledger:
        assert ledger.schema_version == len(MIGRATIONS)
    conn = sqlite3.connect(path)
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert "extra" not in tables


def test_record_synced_stores_every_field(ledger: Ledger) -> None:
    ledger.record_synced(FULL, NOW)

    entry = ledger.get(FULL.grpid)
    assert entry is not None
    assert entry.weigh_in == FULL
    assert entry.status is SyncStatus.SYNCED
    assert entry.attempts == 1
    assert entry.last_error is None
    assert entry.first_seen_at == NOW
    assert entry.synced_at == NOW
    assert ledger.is_synced(FULL.grpid)


def test_missing_body_composition_is_stored_as_null(ledger: Ledger) -> None:
    ledger.record_synced(WEIGHT_ONLY, NOW)

    entry = ledger.get(WEIGHT_ONLY.grpid)
    assert entry is not None
    assert entry.weigh_in == WEIGHT_ONLY
    assert entry.weigh_in.fat_ratio_pct is None


def test_unknown_grpid(ledger: Ledger) -> None:
    assert ledger.get(1) is None
    assert not ledger.is_synced(1)
    assert not ledger.is_exhausted(1, max_attempts=10)


def test_failure_then_success_updates_the_row(ledger: Ledger) -> None:
    later = NOW + timedelta(hours=1)

    ledger.record_failed(FULL, "GarminApiError: 500", NOW)
    failed = ledger.get(FULL.grpid)
    assert failed is not None
    assert failed.status is SyncStatus.FAILED
    assert failed.attempts == 1
    assert failed.last_error == "GarminApiError: 500"
    assert failed.synced_at is None
    assert not ledger.is_synced(FULL.grpid)

    ledger.record_synced(FULL, later)
    synced = ledger.get(FULL.grpid)
    assert synced is not None
    assert synced.status is SyncStatus.SYNCED
    assert synced.attempts == 2
    assert synced.last_error is None
    assert synced.first_seen_at == NOW
    assert synced.synced_at == later


def test_synced_row_is_never_downgraded(ledger: Ledger) -> None:
    ledger.record_synced(FULL, NOW)

    ledger.record_failed(FULL, "late error", NOW + timedelta(hours=1))
    ledger.record_skipped(FULL, SkipReason.IMPLAUSIBLE, NOW + timedelta(hours=2))

    entry = ledger.get(FULL.grpid)
    assert entry is not None
    assert entry.status is SyncStatus.SYNCED
    assert entry.attempts == 1
    assert entry.last_error is None


def test_record_skipped(ledger: Ledger) -> None:
    ledger.record_skipped(FULL, SkipReason.IMPLAUSIBLE, NOW)

    entry = ledger.get(FULL.grpid)
    assert entry is not None
    assert entry.status is SyncStatus.SKIPPED
    assert entry.skip_reason == "implausible"
    assert entry.attempts == 0
    assert not ledger.is_synced(FULL.grpid)


def test_max_attempts(ledger: Ledger) -> None:
    for attempt in range(1, 4):
        assert not ledger.is_exhausted(FULL.grpid, max_attempts=3)
        ledger.record_failed(FULL, f"error {attempt}", NOW + timedelta(hours=attempt))

    entry = ledger.get(FULL.grpid)
    assert entry is not None
    assert entry.attempts == 3
    assert entry.last_error == "error 3"
    assert ledger.is_exhausted(FULL.grpid, max_attempts=3)
    assert not ledger.is_exhausted(FULL.grpid, max_attempts=4)


def test_reset_failed_makes_an_item_retryable_again(ledger: Ledger) -> None:
    for _ in range(3):
        ledger.record_failed(FULL, "error", NOW)
    ledger.record_synced(WEIGHT_ONLY, NOW)

    assert ledger.reset_failed(FULL.grpid) is True
    assert ledger.reset_failed(WEIGHT_ONLY.grpid) is False
    assert ledger.reset_failed(9999) is False

    entry = ledger.get(FULL.grpid)
    assert entry is not None
    assert entry.status is SyncStatus.FAILED
    assert entry.attempts == 0
    assert entry.last_error == "error"
    assert not ledger.is_exhausted(FULL.grpid, max_attempts=3)


def test_reset_all_failed(ledger: Ledger) -> None:
    ledger.record_failed(FULL, "error", NOW)
    ledger.record_failed(WEIGHT_ONLY, "error", NOW)

    assert ledger.reset_all_failed() == 2
    assert ledger.reset_all_failed() == 2
    assert [entry.attempts for entry in ledger.failed()] == [0, 0]


def test_failed_lists_oldest_first_and_counts_by_status(ledger: Ledger) -> None:
    third = WeighIn(grpid=1003, measured_at=NOW - timedelta(days=30), weight_kg=76)
    ledger.record_failed(WEIGHT_ONLY, "error", NOW)
    ledger.record_failed(third, "error", NOW)
    ledger.record_synced(FULL, NOW)

    assert [entry.weigh_in.grpid for entry in ledger.failed()] == [1003, 1002]
    assert ledger.counts_by_status() == {
        SyncStatus.SYNCED: 1,
        SyncStatus.FAILED: 2,
        SyncStatus.SKIPPED: 0,
    }


def test_cursor_only_moves_forward(ledger: Ledger) -> None:
    assert ledger.advance_cursor(1_780_000_000) is True
    assert ledger.advance_cursor(1_780_000_500) is True
    assert ledger.advance_cursor(1_780_000_100) is False
    assert ledger.advance_cursor(1_780_000_500) is False

    assert ledger.cursor == 1_780_000_500


def test_run_timestamps(ledger: Ledger) -> None:
    ledger.mark_run(NOW)
    ledger.mark_success(NOW)
    ledger.mark_run(NOW + timedelta(hours=1))

    assert ledger.last_run_at == NOW + timedelta(hours=1)
    assert ledger.last_success_at == NOW


def test_naive_timestamps_are_rejected(ledger: Ledger) -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ledger.mark_run(datetime(2026, 7, 1, 12, 0))  # noqa: DTZ001


def test_failed_write_is_rolled_back(ledger: Ledger) -> None:
    ledger.record_synced(FULL, NOW)

    with pytest.raises(ValueError, match="timezone-aware"):
        ledger.record_synced(WEIGHT_ONLY, datetime(2026, 7, 1, 12, 0))  # noqa: DTZ001

    assert ledger.get(WEIGHT_ONLY.grpid) is None
    ledger.record_synced(WEIGHT_ONLY, NOW)
    assert ledger.is_synced(WEIGHT_ONLY.grpid)
