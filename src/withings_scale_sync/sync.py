"""The sync engine: one run from Withings fetch to Garmin upload (DESIGN.md §3.1, §5.4).

Depends only on interfaces, so it is tested with a fake Withings source, the fake Garmin
uploader and a real ledger in a temp directory.
"""

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Protocol

from withings_scale_sync.config import Settings
from withings_scale_sync.exit_codes import ExitCode
from withings_scale_sync.garmin.port import (
    GarminApiError,
    GarminAuthError,
    GarminUnavailableError,
    GarminUploader,
    body_composition,
)
from withings_scale_sync.ledger import Ledger
from withings_scale_sync.models import ExistingWeighIn, SkipReason, SyncStatus, WeighIn
from withings_scale_sync.units import format_weight, kg_to_lb
from withings_scale_sync.withings.mapping import map_groups, skip_reason

STALE_AFTER = timedelta(hours=48)
#: Give up on a run after this many Garmin outages in a row; the next run tries again.
MAX_CONSECUTIVE_UNAVAILABLE = 3

ABORT_GARMIN_AUTH = "garmin_auth"
ABORT_GARMIN_UNAVAILABLE = "garmin_unavailable"

log = logging.getLogger(__name__)


class MeasureSource(Protocol):
    """What the engine needs from Withings. ``WithingsClient`` satisfies it."""

    def get_measure_groups(
        self,
        *,
        lastupdate: int | None = None,
        startdate: int | None = None,
        enddate: int | None = None,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True, slots=True)
class ItemError:
    grpid: int
    error_class: str
    message: str
    transient: bool


@dataclass(slots=True)
class SyncResult:
    dry_run: bool = False
    fetched: int = 0
    skipped_already_synced: int = 0
    skipped_no_weight: int = 0
    skipped_duplicate_in_garmin: int = 0
    skipped_implausible: int = 0
    skipped_manual: int = 0
    skipped_max_attempts: int = 0
    uploaded: int = 0
    failed: int = 0
    errors: list[ItemError] = field(default_factory=list)
    #: Why the run stopped early, if it did: ``garmin_auth`` or ``garmin_unavailable``.
    aborted: str | None = None
    abort_message: str | None = None
    stale: bool = False

    @property
    def exit_code(self) -> ExitCode:
        if self.aborted == ABORT_GARMIN_AUTH:
            return ExitCode.GARMIN_REAUTH_REQUIRED
        if self.aborted == ABORT_GARMIN_UNAVAILABLE:
            return ExitCode.GARMIN_UNAVAILABLE
        if self.failed:
            only_outages = all(error.transient for error in self.errors)
            if only_outages and self.uploaded == 0:
                return ExitCode.GARMIN_UNAVAILABLE
            return ExitCode.PARTIAL_FAILURE
        return ExitCode.OK

    def counts(self) -> dict[str, int]:
        return {
            "fetched": self.fetched,
            "skipped_already_synced": self.skipped_already_synced,
            "skipped_no_weight": self.skipped_no_weight,
            "skipped_duplicate_in_garmin": self.skipped_duplicate_in_garmin,
            "skipped_implausible": self.skipped_implausible,
            "skipped_manual": self.skipped_manual,
            "skipped_max_attempts": self.skipped_max_attempts,
            "uploaded": self.uploaded,
            "failed": self.failed,
        }


def _local_midnight_epoch(day: date, settings: Settings) -> int:
    return int(datetime.combine(day, time.min, tzinfo=settings.zone).timestamp())


def fetch_window(
    ledger: Ledger, settings: Settings, now: datetime, since: date | None, until: date | None
) -> dict[str, int]:
    """Arguments for ``get_measure_groups``.

    - Backfill (``since`` given): everything measured from the start of ``since`` to the end
      of ``until`` (or now), in local time.
    - First run (no cursor yet): everything measured since ``SYNC_START_DATE``.
    - Routine run: everything created or modified since the cursor, minus a safety overlap.
    """
    now_epoch = int(now.timestamp())
    if since is not None:
        end = now_epoch
        if until is not None:
            end = min(now_epoch, _local_midnight_epoch(until + timedelta(days=1), settings) - 1)
        return {"startdate": _local_midnight_epoch(since, settings), "enddate": end}
    cursor = ledger.cursor
    if cursor is None:
        start = _local_midnight_epoch(settings.effective_start_date(now), settings)
        return {"startdate": start, "enddate": now_epoch}
    return {"lastupdate": max(0, cursor - settings.lookback_overlap_hours * 3600)}


def _describe(weigh_in: WeighIn, settings: Settings) -> dict[str, Any]:
    fields = body_composition(
        weigh_in,
        include_body_composition=settings.sync_body_composition,
        height_m=settings.height_m,
    )
    return {
        "grpid": weigh_in.grpid,
        "local_time": weigh_in.local_time(settings.zone).isoformat(),
        "weight": format_weight(weigh_in.weight_kg),
        "weight_kg": round(weigh_in.weight_kg, 2),
        "weight_lb": round(kg_to_lb(weigh_in.weight_kg), 1),
        "fields": fields.sent_fields(),
    }


def run_sync(
    withings: MeasureSource,
    garmin: GarminUploader,
    ledger: Ledger,
    settings: Settings,
    now: datetime,
    dry_run: bool = False,
    since: date | None = None,
    until: date | None = None,
) -> SyncResult:
    """Run one sync. With ``dry_run`` nothing is written to the ledger.

    Withings errors propagate to the caller. Garmin errors are handled here: an auth error
    stops the run, anything else fails that one weigh-in and the run carries on.
    """
    result = SyncResult(dry_run=dry_run)
    window = fetch_window(ledger, settings, now, since, until)
    groups = map_groups(withings.get_measure_groups(**window))
    result.fetched = len(groups)
    log.info("withings.fetch.done", extra={"count": len(groups), "window": window})

    garmin_ready = False
    existing_by_day: dict[date, list[ExistingWeighIn]] = {}
    consecutive_unavailable = 0
    done_modified: list[int] = []
    pending_modified: list[int] = []

    def abort(reason: str, exc: Exception) -> None:
        result.aborted = reason
        result.abort_message = str(exc)
        log.error(
            "run.aborted",
            extra={"reason": reason, "error_class": type(exc).__name__, "detail": str(exc)},
        )

    for group in groups:  # oldest first
        if result.aborted:
            pending_modified.append(group.modified)
            continue
        weigh_in = group.weigh_in
        if weigh_in is None:
            result.skipped_no_weight += 1
            done_modified.append(group.modified)
            continue

        entry = ledger.get(weigh_in.grpid)
        if entry is not None and (
            entry.status is SyncStatus.SYNCED or entry.skip_reason == SkipReason.DUPLICATE_IN_GARMIN
        ):
            result.skipped_already_synced += 1
            done_modified.append(group.modified)
            continue

        reason = skip_reason(weigh_in, settings)
        if reason is not None:
            if reason is SkipReason.IMPLAUSIBLE:
                result.skipped_implausible += 1
            else:
                result.skipped_manual += 1
            if not dry_run:
                ledger.record_skipped(weigh_in, reason, now)
            log.info("weighin.skipped", extra={**_describe(weigh_in, settings), "reason": reason})
            done_modified.append(group.modified)
            continue

        if (
            entry is not None
            and entry.status is SyncStatus.FAILED
            and entry.attempts >= settings.max_attempts
        ):
            result.skipped_max_attempts += 1
            log.warning(
                "weighin.skipped",
                extra={
                    "grpid": weigh_in.grpid,
                    "reason": "max_attempts",
                    "attempts": entry.attempts,
                    "last_error": entry.last_error,
                },
            )
            done_modified.append(group.modified)
            continue

        # From here on Garmin is needed. The session is resumed only now, so a run with
        # nothing to upload makes no Garmin calls at all.
        if not garmin_ready:
            try:
                garmin.resume()
            except GarminAuthError as exc:
                abort(ABORT_GARMIN_AUTH, exc)
            except GarminApiError as exc:
                abort(ABORT_GARMIN_UNAVAILABLE, exc)
            if result.aborted:
                pending_modified.append(group.modified)
                continue
            garmin_ready = True

        try:
            if settings.garmin_dedup_check:
                day = weigh_in.local_time(settings.zone).date()
                if day not in existing_by_day:
                    existing_by_day[day] = garmin.list_existing(day)
                if any(existing.matches(weigh_in) for existing in existing_by_day[day]):
                    result.skipped_duplicate_in_garmin += 1
                    if not dry_run:
                        ledger.record_skipped(weigh_in, SkipReason.DUPLICATE_IN_GARMIN, now)
                    log.info(
                        "weighin.skipped",
                        extra={
                            **_describe(weigh_in, settings),
                            "reason": SkipReason.DUPLICATE_IN_GARMIN,
                        },
                    )
                    done_modified.append(group.modified)
                    continue
            garmin.upload(weigh_in)
        except GarminAuthError as exc:
            abort(ABORT_GARMIN_AUTH, exc)
            pending_modified.append(group.modified)
            continue
        except GarminApiError as exc:
            transient = isinstance(exc, GarminUnavailableError)
            result.failed += 1
            result.errors.append(ItemError(weigh_in.grpid, type(exc).__name__, str(exc), transient))
            if not dry_run:
                ledger.record_failed(
                    weigh_in, f"{type(exc).__name__}: {exc}", now, count_attempt=not transient
                )
            log.warning(
                "weighin.failed",
                extra={
                    "grpid": weigh_in.grpid,
                    "error_class": type(exc).__name__,
                    "detail": str(exc),
                },
            )
            pending_modified.append(group.modified)
            consecutive_unavailable = consecutive_unavailable + 1 if transient else 0
            if consecutive_unavailable >= MAX_CONSECUTIVE_UNAVAILABLE:
                abort(ABORT_GARMIN_UNAVAILABLE, exc)
            continue

        consecutive_unavailable = 0
        result.uploaded += 1
        if not dry_run:
            ledger.record_synced(weigh_in, now)
        existing_by_day.setdefault(weigh_in.local_time(settings.zone).date(), []).append(
            ExistingWeighIn(weigh_in.measured_at, weigh_in.weight_kg)
        )
        log.info(
            "weighin.would_upload" if dry_run else "weighin.uploaded",
            extra=_describe(weigh_in, settings),
        )
        done_modified.append(group.modified)

    if dry_run:
        return result

    # The cursor is the highest `modified` handled, held back so that every weigh-in still
    # owed to Garmin is fetched again next time. Backfill leaves it alone: its window says
    # nothing about what else has changed since the last routine run.
    if since is None and done_modified:
        target = max(done_modified)
        if pending_modified:
            target = min(target, min(pending_modified) - 1)
        ledger.advance_cursor(target)

    last_success = ledger.last_success_at
    if last_success is not None and now - last_success > STALE_AFTER:
        result.stale = True
        log.warning(
            "run.stale",
            extra={
                "last_success_at": last_success.astimezone(UTC).isoformat(),
                "hours_since_success": round((now - last_success).total_seconds() / 3600, 1),
            },
        )
    if result.exit_code is ExitCode.OK:
        ledger.mark_success(now)
    return result
