from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from withings_scale_sync.models import SkipReason, SyncStatus, WeighIn

NEW_YORK = ZoneInfo("America/New_York")
AT = datetime(2026, 7, 1, 11, 30, tzinfo=UTC)


def test_status_values_match_ledger_schema() -> None:
    assert {status.value for status in SyncStatus} == {"synced", "failed", "skipped"}
    assert SkipReason.IMPLAUSIBLE == "implausible"


def test_measured_at_is_normalised_to_utc() -> None:
    local = datetime(2026, 7, 1, 7, 30, tzinfo=timezone(timedelta(hours=-4)))

    weigh_in = WeighIn(grpid=1, measured_at=local, weight_kg=75.75)

    assert weigh_in.measured_at == AT
    assert weigh_in.measured_at.tzinfo is UTC


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        WeighIn(grpid=1, measured_at=datetime(2026, 7, 1, 7, 30), weight_kg=75.75)  # noqa: DTZ001


def test_non_positive_weight_is_rejected() -> None:
    with pytest.raises(ValueError, match="positive"):
        WeighIn(grpid=1, measured_at=AT, weight_kg=0)


def test_percent_fat_prefers_the_withings_ratio() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=80, fat_ratio_pct=18.5, fat_mass_kg=20)

    assert weigh_in.percent_fat == 18.5


def test_percent_fat_is_derived_from_fat_mass_when_ratio_is_missing() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=80, fat_mass_kg=16)

    assert weigh_in.percent_fat == pytest.approx(20.0)


def test_percent_hydration() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=80, hydration_kg=44)

    assert weigh_in.percent_hydration == pytest.approx(55.0)


def test_weight_only_weigh_in_has_no_body_composition() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=80)

    assert weigh_in.percent_fat is None
    assert weigh_in.percent_hydration is None


def test_bmi() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=75.75)

    assert weigh_in.bmi(1.78) == pytest.approx(23.91, abs=0.01)
    assert weigh_in.bmi(None) is None


@pytest.mark.parametrize(
    ("utc", "expected_local"),
    [
        # Summer (EDT, UTC-4) and winter (EST, UTC-5).
        (datetime(2026, 7, 1, 11, 30, tzinfo=UTC), datetime(2026, 7, 1, 7, 30)),  # noqa: DTZ001
        (datetime(2026, 12, 1, 11, 30, tzinfo=UTC), datetime(2026, 12, 1, 6, 30)),  # noqa: DTZ001
        # An early-morning UTC time belongs to the previous local day.
        (datetime(2026, 7, 2, 3, 0, tzinfo=UTC), datetime(2026, 7, 1, 23, 0)),  # noqa: DTZ001
        # Either side of the spring-forward change at 07:00 UTC on 2026-03-08.
        (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), datetime(2026, 3, 8, 1, 59)),  # noqa: DTZ001
        (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), datetime(2026, 3, 8, 3, 0)),  # noqa: DTZ001
    ],
)
def test_local_time_is_dst_aware(utc: datetime, expected_local: datetime) -> None:
    weigh_in = WeighIn(grpid=1, measured_at=utc, weight_kg=80)

    assert weigh_in.local_time(NEW_YORK).replace(tzinfo=None) == expected_local
