from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from freezegun import freeze_time

from withings_scale_sync.config import Settings
from withings_scale_sync.exit_codes import ExitCode
from withings_scale_sync.garmin.fake import FakeGarminUploader
from withings_scale_sync.garmin.port import (
    GarminApiError,
    GarminAuthError,
    GarminConsentError,
    GarminUnavailableError,
)
from withings_scale_sync.ledger import Ledger
from withings_scale_sync.models import ExistingWeighIn, SyncStatus
from withings_scale_sync.sync import SyncResult, fetch_window, run_sync

NEW_YORK = ZoneInfo("America/New_York")
NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "withings_client_id": "id",
        "withings_client_secret": "secret",
        "sync_start_date": date(2026, 6, 22),
    }
    return Settings(**(values | overrides))


def group(
    grpid: int,
    when: datetime,
    kg: float = 75.0,
    *,
    modified: datetime | None = None,
    attrib: int = 0,
    weight: bool = True,
) -> dict[str, Any]:
    epoch = int(when.timestamp())
    measures = [{"type": 1, "value": round(kg * 1000), "unit": -3}] if weight else []
    measures.append({"type": 6, "value": 18500, "unit": -3})
    return {
        "grpid": grpid,
        "attrib": attrib,
        "date": epoch,
        "created": epoch + 20,
        "modified": int(modified.timestamp()) if modified else epoch + 20,
        "category": 1,
        "measures": measures,
    }


class FakeWithings:
    """Answers like Withings: `lastupdate` filters on modified, the dates on measured time."""

    def __init__(self, groups: list[dict[str, Any]]) -> None:
        self.groups = groups
        self.calls: list[dict[str, int]] = []

    def get_measure_groups(
        self,
        *,
        lastupdate: int | None = None,
        startdate: int | None = None,
        enddate: int | None = None,
    ) -> list[dict[str, Any]]:
        if lastupdate is not None:
            self.calls.append({"lastupdate": lastupdate})
            matching = [g for g in self.groups if g["modified"] > lastupdate]
        else:
            assert startdate is not None
            assert enddate is not None
            self.calls.append({"startdate": startdate, "enddate": enddate})
            matching = [g for g in self.groups if startdate <= g["date"] <= enddate]
        return list(reversed(matching))  # newest first, as Withings lists them


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    with Ledger(tmp_path / "withings-scale-sync.db") as opened:
        yield opened


def fake_garmin(**kwargs: Any) -> FakeGarminUploader:
    return FakeGarminUploader(tz=NEW_YORK, **kwargs)


D1 = datetime(2026, 7, 1, 11, 30, tzinfo=UTC)
THREE = [group(1, D1, 75.8), group(2, D1 + DAY, 75.5), group(3, D1 + 2 * DAY, 75.2)]


# --- happy path and idempotency -----------------------------------------------------------


def test_happy_path_uploads_everything_oldest_first(ledger: Ledger) -> None:
    withings, garmin = FakeWithings(THREE), fake_garmin()

    result = run_sync(withings, garmin, ledger, settings(), NOW)

    assert result.counts() == SyncResult(fetched=3, uploaded=3).counts()
    assert result.exit_code is ExitCode.OK
    assert garmin.uploaded_grpids == [1, 2, 3]
    assert all(ledger.is_synced(grpid) for grpid in (1, 2, 3))
    assert ledger.cursor == THREE[-1]["modified"]
    assert ledger.last_success_at == NOW


def test_second_run_uploads_nothing(ledger: Ledger) -> None:
    withings, garmin = FakeWithings(THREE), fake_garmin()
    run_sync(withings, garmin, ledger, settings(), NOW)

    second = run_sync(withings, garmin, ledger, settings(), NOW + timedelta(hours=1))

    assert second.uploaded == 0
    # Only what was modified inside the 24 h overlap is fetched again; it is already synced.
    assert second.fetched == second.skipped_already_synced == 1
    assert garmin.uploaded_grpids == [1, 2, 3]
    assert second.exit_code is ExitCode.OK


def test_new_weigh_in_is_picked_up_by_the_next_run(ledger: Ledger) -> None:
    withings, garmin = FakeWithings(list(THREE)), fake_garmin()
    run_sync(withings, garmin, ledger, settings(), NOW)
    withings.groups.append(group(4, NOW + timedelta(minutes=30), 75.0))

    result = run_sync(withings, garmin, ledger, settings(), NOW + timedelta(hours=1))

    assert result.uploaded == 1
    assert garmin.uploaded_grpids == [1, 2, 3, 4]


def test_nothing_new_is_a_success_and_makes_no_garmin_calls(ledger: Ledger) -> None:
    garmin = fake_garmin(session_error=GarminAuthError("would fail if called"))

    result = run_sync(FakeWithings([]), garmin, ledger, settings(), NOW)

    assert result.counts() == SyncResult().counts()
    assert result.exit_code is ExitCode.OK
    assert not garmin.logged_in
    assert ledger.cursor is None
    assert ledger.last_success_at == NOW


# --- fetch window -------------------------------------------------------------------------


def test_first_run_fetches_from_the_start_date_in_local_time(ledger: Ledger) -> None:
    withings = FakeWithings([])

    run_sync(withings, fake_garmin(), ledger, settings(), NOW)

    # Midnight on 22 June in New York is 04:00 UTC.
    assert withings.calls == [
        {
            "startdate": int(datetime(2026, 6, 22, 4, 0, tzinfo=UTC).timestamp()),
            "enddate": int(NOW.timestamp()),
        }
    ]


def test_later_runs_fetch_from_the_cursor_minus_the_overlap(ledger: Ledger) -> None:
    ledger.advance_cursor(1_783_000_000)
    withings = FakeWithings([])

    run_sync(withings, fake_garmin(), ledger, settings(lookback_overlap_hours=6), NOW)

    assert withings.calls == [{"lastupdate": 1_783_000_000 - 6 * 3600}]


def test_default_start_is_seven_days_ago(ledger: Ledger) -> None:
    window = fetch_window(ledger, settings(sync_start_date=None), NOW, None, None)

    assert window["startdate"] == int(datetime(2026, 7, 3, 4, 0, tzinfo=UTC).timestamp())


@pytest.mark.parametrize(
    ("frozen", "start_date", "expected_start_utc"),
    [
        # Spring forward, 2026-03-08: midnight is still EST (UTC-5); the next day is EDT (UTC-4).
        ("2026-03-08 12:00:00", date(2026, 3, 8), datetime(2026, 3, 8, 5, 0, tzinfo=UTC)),
        ("2026-03-09 12:00:00", date(2026, 3, 9), datetime(2026, 3, 9, 4, 0, tzinfo=UTC)),
        # Fall back, 2026-11-01: midnight is still EDT (UTC-4); the next day is EST (UTC-5).
        ("2026-11-01 12:00:00", date(2026, 11, 1), datetime(2026, 11, 1, 4, 0, tzinfo=UTC)),
        ("2026-11-02 12:00:00", date(2026, 11, 2), datetime(2026, 11, 2, 5, 0, tzinfo=UTC)),
    ],
)
def test_window_start_across_dst_changes(
    ledger: Ledger, frozen: str, start_date: date, expected_start_utc: datetime
) -> None:
    with freeze_time(frozen):
        now = datetime.now(UTC)
        window = fetch_window(ledger, settings(sync_start_date=start_date), now, None, None)

    assert window["startdate"] == int(expected_start_utc.timestamp())


@pytest.mark.parametrize(
    ("frozen", "expected_default_start"),
    [
        # 03:30 UTC on 15 March is 23:30 on the 14th in New York; seven days back is the 7th,
        # whose midnight is before the change and therefore EST.
        ("2026-03-15 03:30:00", datetime(2026, 3, 7, 5, 0, tzinfo=UTC)),
        ("2026-11-08 12:00:00", datetime(2026, 11, 1, 4, 0, tzinfo=UTC)),
    ],
)
def test_default_start_date_across_dst_changes(
    ledger: Ledger, frozen: str, expected_default_start: datetime
) -> None:
    with freeze_time(frozen):
        window = fetch_window(ledger, settings(sync_start_date=None), datetime.now(UTC), None, None)

    assert window["startdate"] == int(expected_default_start.timestamp())


@pytest.mark.parametrize(
    ("measured_utc", "local_day", "local_time"),
    [
        (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), date(2026, 3, 8), "2026-03-08T01:59:00-05:00"),
        (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), date(2026, 3, 8), "2026-03-08T03:00:00-04:00"),
        (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), date(2026, 11, 1), "2026-11-01T01:30:00-04:00"),
        (datetime(2026, 11, 1, 6, 30, tzinfo=UTC), date(2026, 11, 1), "2026-11-01T01:30:00-05:00"),
        # Late evening local time is already the next day in UTC.
        (datetime(2026, 11, 2, 3, 30, tzinfo=UTC), date(2026, 11, 1), "2026-11-01T22:30:00-05:00"),
    ],
)
def test_weigh_ins_at_dst_boundaries_use_the_right_local_day(
    ledger: Ledger,
    caplog: pytest.LogCaptureFixture,
    measured_utc: datetime,
    local_day: date,
    local_time: str,
) -> None:
    garmin = fake_garmin()
    caplog.set_level("INFO")

    # Not under freeze_time: freezegun's fake datetime drops `fold` in astimezone(), which
    # would misreport the repeated 01:30 on the night the clocks go back.
    now = measured_utc + timedelta(hours=1)
    config = settings(sync_start_date=local_day - DAY)
    result = run_sync(FakeWithings([group(1, measured_utc)]), garmin, ledger, config, now)

    assert result.uploaded == 1
    assert garmin.days_listed == [local_day]
    (uploaded,) = [r for r in caplog.records if r.message == "weighin.uploaded"]
    assert uploaded.__dict__["local_time"] == local_time
    entry = ledger.get(1)
    assert entry is not None
    assert entry.weigh_in.measured_at == measured_utc


# --- failures and the cursor --------------------------------------------------------------


def test_one_failure_does_not_stop_the_others_and_holds_the_cursor_back(ledger: Ledger) -> None:
    withings = FakeWithings(THREE)
    garmin = fake_garmin(upload_errors={2: [GarminApiError("HTTP 400")]})

    result = run_sync(withings, garmin, ledger, settings(), NOW)

    assert garmin.uploaded_grpids == [1, 3]
    assert (result.uploaded, result.failed) == (2, 1)
    assert result.exit_code is ExitCode.PARTIAL_FAILURE
    assert [(e.grpid, e.error_class, e.transient) for e in result.errors] == [
        (2, "GarminApiError", False)
    ]
    failed = ledger.get(2)
    assert failed is not None
    assert failed.status is SyncStatus.FAILED
    assert failed.attempts == 1
    assert failed.last_error == "GarminApiError: HTTP 400"
    # The cursor stops just short of the failed weigh-in, although a later one succeeded.
    assert ledger.cursor == THREE[1]["modified"] - 1
    assert ledger.last_success_at is None


def test_failed_weigh_in_is_retried_on_the_next_run(ledger: Ledger) -> None:
    withings = FakeWithings(THREE)
    garmin = fake_garmin(upload_errors={2: [GarminApiError("HTTP 400")]})
    # No overlap, to prove the cursor alone brings the failed weigh-in back.
    config = settings(lookback_overlap_hours=0)
    run_sync(withings, garmin, ledger, config, NOW)

    second = run_sync(withings, garmin, ledger, config, NOW + timedelta(hours=1))

    assert garmin.uploaded_grpids == [1, 3, 2]
    assert (second.uploaded, second.failed) == (1, 0)
    assert second.exit_code is ExitCode.OK
    retried = ledger.get(2)
    assert retried is not None
    assert retried.status is SyncStatus.SYNCED
    assert retried.attempts == 2
    assert ledger.cursor == THREE[2]["modified"]
    assert ledger.last_success_at == NOW + timedelta(hours=1)


def test_weigh_in_that_keeps_failing_stops_being_retried_at_max_attempts(ledger: Ledger) -> None:
    withings = FakeWithings([group(1, D1)])
    garmin = fake_garmin(upload_errors={1: [GarminApiError("HTTP 400")] * 5})
    config = settings(max_attempts=2)

    codes = [
        run_sync(withings, garmin, ledger, config, NOW + timedelta(hours=n)).exit_code
        for n in range(3)
    ]

    assert codes == [ExitCode.PARTIAL_FAILURE, ExitCode.PARTIAL_FAILURE, ExitCode.OK]
    assert garmin.attempts == [1, 1]
    entry = ledger.get(1)
    assert entry is not None
    assert (entry.status, entry.attempts) == (SyncStatus.FAILED, 2)

    ledger.reset_failed(1)
    garmin.upload_errors.clear()
    retried = run_sync(withings, garmin, ledger, config, NOW + timedelta(hours=4))
    assert retried.uploaded == 1


def test_garmin_auth_error_mid_run_stops_immediately_with_exit_21(ledger: Ledger) -> None:
    withings = FakeWithings(THREE)
    garmin = fake_garmin(upload_errors={2: [GarminAuthError("session expired")]})

    result = run_sync(withings, garmin, ledger, settings(), NOW)

    assert result.exit_code is ExitCode.GARMIN_REAUTH_REQUIRED
    assert result.exit_code == 21
    assert result.aborted == "garmin_auth"
    assert result.abort_message == "session expired"
    assert garmin.attempts == [1, 2]
    assert garmin.uploaded_grpids == [1]
    # The weigh-in that hit the auth error is not blamed for it.
    assert ledger.get(2) is None
    assert result.failed == 0
    assert ledger.cursor == THREE[0]["modified"]
    assert ledger.last_success_at is None


def test_run_resumes_after_reauth(ledger: Ledger) -> None:
    withings = FakeWithings(THREE)
    garmin = fake_garmin(upload_errors={2: [GarminAuthError("session expired")]})
    run_sync(withings, garmin, ledger, settings(), NOW)

    result = run_sync(withings, garmin, ledger, settings(), NOW + timedelta(hours=1))

    assert garmin.uploaded_grpids == [1, 2, 3]
    assert result.exit_code is ExitCode.OK


def test_invalid_garmin_session_at_resume_exits_21_without_uploading(ledger: Ledger) -> None:
    garmin = fake_garmin(session_error=GarminAuthError("no session"))

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW)

    assert result.exit_code == 21
    assert garmin.attempts == []
    assert ledger.cursor is None


def test_missing_upload_consent_stops_the_run_with_exit_21(ledger: Ledger) -> None:
    garmin = fake_garmin(upload_errors={1: [GarminConsentError("grant upload consent")]})

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW)

    assert result.exit_code == 21
    assert garmin.attempts == [1]


def test_garmin_outage_stops_after_three_in_a_row_and_does_not_use_up_attempts(
    ledger: Ledger,
) -> None:
    groups = [group(n, D1 + n * DAY) for n in range(1, 6)]
    down = {n: [GarminUnavailableError("HTTP 503")] for n in range(1, 6)}
    garmin = fake_garmin(upload_errors=down)

    result = run_sync(FakeWithings(groups), garmin, ledger, settings(), NOW)

    assert result.exit_code is ExitCode.GARMIN_UNAVAILABLE
    assert result.aborted == "garmin_unavailable"
    assert garmin.attempts == [1, 2, 3]
    assert result.failed == 3
    for grpid in (1, 2, 3):
        entry = ledger.get(grpid)
        assert entry is not None
        assert (entry.status, entry.attempts) == (SyncStatus.FAILED, 0)
    assert ledger.cursor is None

    garmin.upload_errors.clear()  # Garmin is back
    recovered = run_sync(FakeWithings(groups), garmin, ledger, settings(), NOW + DAY)
    assert recovered.uploaded == 5
    assert recovered.exit_code is ExitCode.OK


def test_isolated_outage_with_other_uploads_succeeding_is_a_partial_failure(
    ledger: Ledger,
) -> None:
    garmin = fake_garmin(upload_errors={2: [GarminUnavailableError("timeout")]})

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW)

    assert (result.uploaded, result.failed) == (2, 1)
    assert result.exit_code is ExitCode.PARTIAL_FAILURE


def test_garmin_down_at_resume_exits_31(ledger: Ledger) -> None:
    garmin = fake_garmin(session_error=GarminUnavailableError("could not reach Garmin"))

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW)

    assert result.exit_code == 31
    assert garmin.attempts == []


# --- skips --------------------------------------------------------------------------------


def test_group_without_weight_is_skipped(ledger: Ledger) -> None:
    groups = [group(1, D1), group(2, D1 + DAY, weight=False)]
    garmin = fake_garmin()

    result = run_sync(FakeWithings(groups), garmin, ledger, settings(), NOW)

    assert (result.uploaded, result.skipped_no_weight) == (1, 1)
    assert ledger.get(2) is None
    assert ledger.cursor == groups[1]["modified"]


def test_implausible_and_manual_weigh_ins_are_skipped_and_recorded(ledger: Ledger) -> None:
    groups = [group(1, D1, 6.2), group(2, D1 + DAY, 75.4, attrib=2), group(3, D1 + 2 * DAY)]
    garmin = fake_garmin()

    result = run_sync(
        FakeWithings(groups), garmin, ledger, settings(sync_manual_entries=False), NOW
    )

    assert garmin.uploaded_grpids == [3]
    assert (result.skipped_implausible, result.skipped_manual) == (1, 1)
    assert result.exit_code is ExitCode.OK
    pet, manual = ledger.get(1), ledger.get(2)
    assert pet is not None
    assert manual is not None
    assert (pet.status, pet.skip_reason) == (SyncStatus.SKIPPED, "implausible")
    assert (manual.status, manual.skip_reason) == (SyncStatus.SKIPPED, "manual_entry")


def test_manual_weigh_ins_are_uploaded_by_default(ledger: Ledger) -> None:
    garmin = fake_garmin()

    run_sync(FakeWithings([group(1, D1, attrib=2)]), garmin, ledger, settings(), NOW)

    assert garmin.uploaded_grpids == [1]


def test_weigh_in_already_in_garmin_is_skipped(ledger: Ledger) -> None:
    already = ExistingWeighIn(D1 + DAY + timedelta(seconds=45), 75.53)
    garmin = fake_garmin(existing=[already])

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW)

    assert garmin.uploaded_grpids == [1, 3]
    assert result.skipped_duplicate_in_garmin == 1
    assert result.exit_code is ExitCode.OK
    entry = ledger.get(2)
    assert entry is not None
    assert (entry.status, entry.skip_reason) == (SyncStatus.SKIPPED, "duplicate_in_garmin")
    assert ledger.cursor == THREE[2]["modified"]


def test_garmin_is_asked_once_per_day_and_not_again_on_later_runs(ledger: Ledger) -> None:
    same_day = [group(1, D1, 75.8), group(2, D1 + timedelta(hours=8), 76.1)]
    garmin = fake_garmin(existing=[ExistingWeighIn(D1, 75.8)])

    run_sync(FakeWithings(same_day), garmin, ledger, settings(), NOW)
    run_sync(FakeWithings(same_day), garmin, ledger, settings(), NOW + timedelta(hours=1))

    assert garmin.days_listed == [date(2026, 7, 1)]
    assert garmin.uploaded_grpids == [2]


def test_losing_the_ledger_does_not_create_duplicates(tmp_path: Path) -> None:
    withings, garmin = FakeWithings(THREE), fake_garmin()
    with Ledger(tmp_path / "first.db") as first:
        run_sync(withings, garmin, first, settings(), NOW)

    with Ledger(tmp_path / "fresh.db") as fresh:
        result = run_sync(withings, garmin, fresh, settings(), NOW + timedelta(hours=1))

    assert garmin.uploaded_grpids == [1, 2, 3]
    assert (result.uploaded, result.skipped_duplicate_in_garmin) == (0, 3)


def test_dedup_check_can_be_switched_off(ledger: Ledger) -> None:
    garmin = fake_garmin(existing=[ExistingWeighIn(D1, 75.8)])

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(garmin_dedup_check=False), NOW)

    assert result.uploaded == 3
    assert garmin.days_listed == []


def test_two_identical_readings_minutes_apart_are_uploaded_once(ledger: Ledger) -> None:
    twice = [group(1, D1, 75.8), group(2, D1 + timedelta(seconds=60), 75.8)]
    garmin = fake_garmin()

    result = run_sync(FakeWithings(twice), garmin, ledger, settings(), NOW)

    assert garmin.uploaded_grpids == [1]
    assert result.skipped_duplicate_in_garmin == 1


# --- dry run ------------------------------------------------------------------------------


def test_dry_run_reports_but_writes_nothing_to_the_ledger(ledger: Ledger) -> None:
    garmin = fake_garmin()

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW, dry_run=True)

    assert result.dry_run
    assert result.uploaded == 3
    assert garmin.uploaded_grpids == [1, 2, 3]
    assert ledger.counts_by_status() == dict.fromkeys(SyncStatus, 0)
    assert ledger.cursor is None
    assert ledger.last_success_at is None


def test_dry_run_skips_what_is_already_synced(ledger: Ledger) -> None:
    run_sync(FakeWithings(THREE[:2]), fake_garmin(), ledger, settings(), NOW)
    cursor = ledger.cursor
    garmin = fake_garmin()

    result = run_sync(
        FakeWithings(THREE), garmin, ledger, settings(), NOW + timedelta(hours=1), dry_run=True
    )

    assert garmin.uploaded_grpids == [3]
    assert result.skipped_already_synced == 1
    assert ledger.cursor == cursor
    assert not ledger.is_synced(3)


def test_dry_run_logs_would_upload_with_both_units(
    ledger: Ledger, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")

    run_sync(
        FakeWithings([group(1, D1, 75.75)]), fake_garmin(), ledger, settings(), NOW, dry_run=True
    )

    (record,) = [r for r in caplog.records if r.message == "weighin.would_upload"]
    fields = record.__dict__
    assert fields["grpid"] == 1
    assert fields["weight"] == "75.75kg (167.0lb)"
    assert fields["local_time"] == "2026-07-01T07:30:00-04:00"
    assert fields["fields"] == ["weight", "percent_fat"]
    assert not [r for r in caplog.records if r.message == "weighin.uploaded"]


# --- backfill -----------------------------------------------------------------------------


def test_backfill_window_covers_whole_local_days(ledger: Ledger) -> None:
    withings = FakeWithings([])

    run_sync(
        withings,
        fake_garmin(),
        ledger,
        settings(),
        NOW,
        since=date(2026, 6, 22),
        until=date(2026, 6, 30),
    )

    assert withings.calls == [
        {
            "startdate": int(datetime(2026, 6, 22, 4, 0, tzinfo=UTC).timestamp()),
            "enddate": int(datetime(2026, 7, 1, 4, 0, tzinfo=UTC).timestamp()) - 1,
        }
    ]


def test_backfill_without_until_runs_to_now_and_never_into_the_future(ledger: Ledger) -> None:
    open_ended = fetch_window(ledger, settings(), NOW, date(2026, 6, 22), None)
    future = fetch_window(ledger, settings(), NOW, date(2026, 6, 22), date(2027, 1, 1))

    assert open_ended["enddate"] == future["enddate"] == int(NOW.timestamp())


def test_backfill_ignores_the_cursor_and_leaves_it_alone(ledger: Ledger) -> None:
    ledger.advance_cursor(THREE[2]["modified"])
    garmin = fake_garmin()

    result = run_sync(FakeWithings(THREE), garmin, ledger, settings(), NOW, since=date(2026, 7, 1))

    assert result.uploaded == 3
    assert ledger.cursor == THREE[2]["modified"]


def test_backfill_and_run_are_idempotent_with_each_other(ledger: Ledger) -> None:
    withings, garmin = FakeWithings(THREE), fake_garmin()

    run_sync(withings, garmin, ledger, settings(), NOW, since=date(2026, 7, 1))
    routine = run_sync(withings, garmin, ledger, settings(), NOW + timedelta(hours=1))
    again = run_sync(withings, garmin, ledger, settings(), NOW + DAY, since=date(2026, 7, 1))

    assert garmin.uploaded_grpids == [1, 2, 3]
    assert (routine.uploaded, routine.skipped_already_synced) == (0, 3)
    assert (again.uploaded, again.skipped_already_synced) == (0, 3)


# --- staleness ----------------------------------------------------------------------------


def test_stale_warning_when_last_success_is_older_than_48_hours(
    ledger: Ledger, caplog: pytest.LogCaptureFixture
) -> None:
    ledger.mark_success(NOW - timedelta(hours=49))

    result = run_sync(FakeWithings([]), fake_garmin(), ledger, settings(), NOW)

    assert result.stale
    assert result.exit_code is ExitCode.OK
    (record,) = [r for r in caplog.records if r.message == "run.stale"]
    assert record.levelname == "WARNING"
    assert ledger.last_success_at == NOW


def test_no_stale_warning_for_a_recent_success_or_a_first_run(
    ledger: Ledger, caplog: pytest.LogCaptureFixture
) -> None:
    first = run_sync(FakeWithings([]), fake_garmin(), ledger, settings(), NOW)
    second = run_sync(
        FakeWithings([]), fake_garmin(), ledger, settings(), NOW + timedelta(hours=47)
    )

    assert not first.stale
    assert not second.stale
    assert not [r for r in caplog.records if r.message == "run.stale"]
