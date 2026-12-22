"""SQLite sync ledger: which weigh-ins have been uploaded, and the fetch cursor (DESIGN.md §5.5)."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from withings_scale_sync.models import SkipReason, SyncStatus, WeighIn

CURSOR_KEY = "withings_cursor"
LAST_RUN_KEY = "last_run_at"
LAST_SUCCESS_KEY = "last_success_at"

# Forward-only migrations. Entry N brings the schema from version N to N+1. Never edit an
# entry that has shipped; append a new one.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """
        CREATE TABLE weigh_ins (
            withings_grpid      INTEGER PRIMARY KEY,
            measured_at_utc     TEXT    NOT NULL,
            weight_kg           REAL    NOT NULL,
            fat_ratio_pct       REAL,
            fat_mass_kg         REAL,
            fat_free_mass_kg    REAL,
            muscle_mass_kg      REAL,
            bone_mass_kg        REAL,
            hydration_kg        REAL,
            visceral_fat_index  REAL,
            source_attrib       INTEGER,
            status              TEXT    NOT NULL
                                CHECK (status IN ('synced','failed','skipped')),
            skip_reason         TEXT,
            attempts            INTEGER NOT NULL DEFAULT 0,
            last_error          TEXT,
            first_seen_at       TEXT    NOT NULL,
            synced_at           TEXT
        )
        """,
        "CREATE INDEX weigh_ins_status ON weigh_ins (status)",
        """
        CREATE TABLE kv (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
    ),
)


class LedgerError(Exception):
    """The ledger cannot be used as it is (for example, written by a newer version)."""


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    weigh_in: WeighIn
    status: SyncStatus
    skip_reason: str | None
    attempts: int
    last_error: str | None
    first_seen_at: datetime
    synced_at: datetime | None


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("timestamps written to the ledger must be timezone-aware")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


_UPSERT = """
INSERT INTO weigh_ins (
    withings_grpid, measured_at_utc, weight_kg, fat_ratio_pct, fat_mass_kg, fat_free_mass_kg,
    muscle_mass_kg, bone_mass_kg, hydration_kg, visceral_fat_index, source_attrib,
    status, skip_reason, attempts, last_error, first_seen_at, synced_at
) VALUES (
    :grpid, :measured_at, :weight_kg, :fat_ratio_pct, :fat_mass_kg, :fat_free_mass_kg,
    :muscle_mass_kg, :bone_mass_kg, :hydration_kg, :visceral_fat_index, :source_attrib,
    :status, :skip_reason, :attempts, :last_error, :now, :synced_at
)
ON CONFLICT (withings_grpid) DO UPDATE SET
    measured_at_utc = excluded.measured_at_utc,
    weight_kg = excluded.weight_kg,
    fat_ratio_pct = excluded.fat_ratio_pct,
    fat_mass_kg = excluded.fat_mass_kg,
    fat_free_mass_kg = excluded.fat_free_mass_kg,
    muscle_mass_kg = excluded.muscle_mass_kg,
    bone_mass_kg = excluded.bone_mass_kg,
    hydration_kg = excluded.hydration_kg,
    visceral_fat_index = excluded.visceral_fat_index,
    source_attrib = excluded.source_attrib,
    status = excluded.status,
    skip_reason = excluded.skip_reason,
    attempts = weigh_ins.attempts + excluded.attempts,
    last_error = excluded.last_error,
    synced_at = excluded.synced_at
"""
# A weigh-in that reached Garmin stays 'synced' whatever is recorded about it afterwards.
_UPSERT_UNLESS_SYNCED = _UPSERT + "WHERE weigh_ins.status != 'synced'"


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create the file ourselves so it is 0600; SQLite gives its WAL files the same mode.
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
        # isolation_level=None: transactions are opened explicitly in _transaction().
        self._conn = sqlite3.connect(path, isolation_level=None, timeout=10)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # --- schema -----------------------------------------------------------------------------

    @property
    def schema_version(self) -> int:
        row = self._conn.execute("SELECT version FROM schema_version").fetchone()
        return int(row["version"])

    def _migrate(self) -> None:
        with self._transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = conn.execute("SELECT version FROM schema_version").fetchone()
            if row is None:
                conn.execute("INSERT INTO schema_version (version) VALUES (0)")
                current = 0
            else:
                current = int(row["version"])
            if current > len(MIGRATIONS):
                raise LedgerError(
                    f"{self.path} has schema version {current}, but this build only knows "
                    f"version {len(MIGRATIONS)}. Deploy a newer image."
                )
            for version, statements in enumerate(MIGRATIONS[current:], start=current + 1):
                for statement in statements:
                    conn.execute(statement)
                conn.execute("UPDATE schema_version SET version = ?", (version,))

    # --- weigh-ins --------------------------------------------------------------------------

    def _write(
        self,
        sql: str,
        weigh_in: WeighIn,
        now: datetime,
        *,
        status: SyncStatus,
        attempts: int,
        skip_reason: str | None = None,
        last_error: str | None = None,
        synced_at: datetime | None = None,
    ) -> None:
        with self._transaction() as conn:
            conn.execute(
                sql,
                {
                    "grpid": weigh_in.grpid,
                    "measured_at": _iso(weigh_in.measured_at),
                    "weight_kg": weigh_in.weight_kg,
                    "fat_ratio_pct": weigh_in.fat_ratio_pct,
                    "fat_mass_kg": weigh_in.fat_mass_kg,
                    "fat_free_mass_kg": weigh_in.fat_free_mass_kg,
                    "muscle_mass_kg": weigh_in.muscle_mass_kg,
                    "bone_mass_kg": weigh_in.bone_mass_kg,
                    "hydration_kg": weigh_in.hydration_kg,
                    "visceral_fat_index": weigh_in.visceral_fat_index,
                    "source_attrib": weigh_in.source_attrib,
                    "status": status.value,
                    "skip_reason": skip_reason,
                    "attempts": attempts,
                    "last_error": last_error,
                    "now": _iso(now),
                    "synced_at": None if synced_at is None else _iso(synced_at),
                },
            )

    def record_synced(self, weigh_in: WeighIn, now: datetime) -> None:
        """Record a successful upload. Counts as one attempt and clears any earlier error."""
        self._write(_UPSERT, weigh_in, now, status=SyncStatus.SYNCED, attempts=1, synced_at=now)

    def record_failed(
        self, weigh_in: WeighIn, error: str, now: datetime, *, count_attempt: bool = True
    ) -> None:
        """Record a failed upload. Has no effect on an already-synced weigh-in.

        Pass ``count_attempt=False`` for failures that say nothing about the weigh-in itself
        (Garmin down or rate-limiting), so an outage cannot use up its ``MAX_ATTEMPTS``.
        """
        self._write(
            _UPSERT_UNLESS_SYNCED,
            weigh_in,
            now,
            status=SyncStatus.FAILED,
            attempts=1 if count_attempt else 0,
            last_error=error,
        )

    def record_skipped(self, weigh_in: WeighIn, reason: SkipReason, now: datetime) -> None:
        """Record a deliberate skip. Has no effect on an already-synced weigh-in."""
        self._write(
            _UPSERT_UNLESS_SYNCED,
            weigh_in,
            now,
            status=SyncStatus.SKIPPED,
            attempts=0,
            skip_reason=reason.value,
        )

    @staticmethod
    def _entry(row: sqlite3.Row) -> LedgerEntry:
        synced_at = row["synced_at"]
        return LedgerEntry(
            weigh_in=WeighIn(
                grpid=row["withings_grpid"],
                measured_at=datetime.fromisoformat(row["measured_at_utc"]),
                weight_kg=row["weight_kg"],
                fat_ratio_pct=row["fat_ratio_pct"],
                fat_mass_kg=row["fat_mass_kg"],
                fat_free_mass_kg=row["fat_free_mass_kg"],
                muscle_mass_kg=row["muscle_mass_kg"],
                bone_mass_kg=row["bone_mass_kg"],
                hydration_kg=row["hydration_kg"],
                visceral_fat_index=row["visceral_fat_index"],
                source_attrib=row["source_attrib"],
            ),
            status=SyncStatus(row["status"]),
            skip_reason=row["skip_reason"],
            attempts=row["attempts"],
            last_error=row["last_error"],
            first_seen_at=datetime.fromisoformat(row["first_seen_at"]),
            synced_at=None if synced_at is None else datetime.fromisoformat(synced_at),
        )

    def get(self, grpid: int) -> LedgerEntry | None:
        row = self._conn.execute(
            "SELECT * FROM weigh_ins WHERE withings_grpid = ?", (grpid,)
        ).fetchone()
        return None if row is None else self._entry(row)

    def is_synced(self, grpid: int) -> bool:
        entry = self.get(grpid)
        return entry is not None and entry.status is SyncStatus.SYNCED

    def is_exhausted(self, grpid: int, max_attempts: int) -> bool:
        """True if the weigh-in has failed ``max_attempts`` times and is no longer retried."""
        entry = self.get(grpid)
        return (
            entry is not None
            and entry.status is SyncStatus.FAILED
            and entry.attempts >= max_attempts
        )

    def failed(self) -> list[LedgerEntry]:
        with closing(
            self._conn.execute(
                "SELECT * FROM weigh_ins WHERE status = 'failed' ORDER BY measured_at_utc"
            )
        ) as cursor:
            return [self._entry(row) for row in cursor]

    def counts_by_status(self) -> dict[SyncStatus, int]:
        counts = dict.fromkeys(SyncStatus, 0)
        for row in self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM weigh_ins GROUP BY status"
        ):
            counts[SyncStatus(row["status"])] = row["n"]
        return counts

    def reset_failed(self, grpid: int) -> bool:
        """Make one failed weigh-in eligible for retry. Returns False if it is not failed."""
        with self._transaction() as conn:
            cursor = conn.execute(
                "UPDATE weigh_ins SET attempts = 0 WHERE withings_grpid = ? AND status = 'failed'",
                (grpid,),
            )
            return cursor.rowcount > 0

    def reset_all_failed(self) -> int:
        with self._transaction() as conn:
            return conn.execute(
                "UPDATE weigh_ins SET attempts = 0 WHERE status = 'failed'"
            ).rowcount

    # --- key/value state --------------------------------------------------------------------

    def _get_kv(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def _set_kv(self, conn: sqlite3.Connection, key: str, value: str) -> None:
        conn.execute(
            "INSERT INTO kv (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _get_time(self, key: str) -> datetime | None:
        value = self._get_kv(key)
        return None if value is None else datetime.fromisoformat(value)

    @property
    def cursor(self) -> int | None:
        """Withings ``lastupdate`` cursor as a Unix epoch, or ``None`` before the first run."""
        value = self._get_kv(CURSOR_KEY)
        return None if value is None else int(value)

    def advance_cursor(self, epoch: int) -> bool:
        """Move the cursor forward to ``epoch``. It never moves backwards. Returns True if moved."""
        with self._transaction() as conn:
            row = conn.execute("SELECT value FROM kv WHERE key = ?", (CURSOR_KEY,)).fetchone()
            if row is not None and int(row["value"]) >= epoch:
                return False
            self._set_kv(conn, CURSOR_KEY, str(epoch))
            return True

    @property
    def last_run_at(self) -> datetime | None:
        return self._get_time(LAST_RUN_KEY)

    @property
    def last_success_at(self) -> datetime | None:
        return self._get_time(LAST_SUCCESS_KEY)

    def mark_run(self, now: datetime) -> None:
        with self._transaction() as conn:
            self._set_kv(conn, LAST_RUN_KEY, _iso(now))

    def mark_success(self, now: datetime) -> None:
        with self._transaction() as conn:
            self._set_kv(conn, LAST_SUCCESS_KEY, _iso(now))
