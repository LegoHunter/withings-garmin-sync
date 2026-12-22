from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from withings_scale_sync.garmin.fake import FakeGarminUploader
from withings_scale_sync.garmin.port import (
    BodyComposition,
    GarminApiError,
    GarminAuthError,
    GarminConsentError,
    GarminUnavailableError,
    GarminUploader,
    body_composition,
)
from withings_scale_sync.models import ExistingWeighIn, WeighIn

AT = datetime(2026, 7, 1, 11, 30, tzinfo=UTC)
FULL = WeighIn(
    grpid=1,
    measured_at=AT,
    weight_kg=75.75,
    fat_ratio_pct=18.5,
    fat_mass_kg=14.014,
    fat_free_mass_kg=61.736,
    muscle_mass_kg=58.6,
    bone_mass_kg=3.1,
    hydration_kg=42.2,
    visceral_fat_index=4.4,
)


def test_error_hierarchy() -> None:
    assert issubclass(GarminConsentError, GarminAuthError)
    assert issubclass(GarminUnavailableError, GarminApiError)
    assert not issubclass(GarminApiError, GarminAuthError)


def test_fake_satisfies_the_port() -> None:
    uploader: GarminUploader = FakeGarminUploader()
    uploader.resume()
    uploader.upload(FULL)


def test_full_mapping() -> None:
    assert body_composition(FULL, height_m=1.78) == BodyComposition(
        weight=75.75,
        percent_fat=18.5,
        percent_hydration=55.71,
        bone_mass=3.1,
        muscle_mass=58.6,
        visceral_fat_rating=4.0,
        bmi=23.9,
    )


def test_fat_percent_is_derived_when_withings_gives_only_fat_mass() -> None:
    weigh_in = WeighIn(grpid=1, measured_at=AT, weight_kg=80, fat_mass_kg=16)

    assert body_composition(weigh_in).percent_fat == 20.0


def test_weight_only_weigh_in_sends_only_weight() -> None:
    fields = body_composition(WeighIn(grpid=1, measured_at=AT, weight_kg=75.5))

    assert fields == BodyComposition(weight=75.5)
    assert fields.sent_fields() == ["weight"]


def test_bmi_is_omitted_without_height() -> None:
    assert body_composition(FULL).bmi is None


def test_body_composition_can_be_switched_off() -> None:
    fields = body_composition(FULL, include_body_composition=False, height_m=1.78)

    assert fields == BodyComposition(weight=75.75, bmi=23.9)


def test_sent_fields_lists_what_is_present() -> None:
    assert body_composition(FULL).sent_fields() == [
        "weight",
        "percent_fat",
        "percent_hydration",
        "bone_mass",
        "muscle_mass",
        "visceral_fat_rating",
    ]


@pytest.mark.parametrize(
    ("offset", "weight", "expected"),
    [
        (timedelta(0), 75.75, True),
        (timedelta(minutes=2), 75.80, True),
        (timedelta(minutes=-2), 75.70, True),
        (timedelta(minutes=2, seconds=1), 75.75, False),
        (timedelta(0), 75.81, False),
        (timedelta(0), 75.69, False),
        (timedelta(hours=12), 75.75, False),
    ],
)
def test_existing_weigh_in_matching(offset: timedelta, weight: float, expected: bool) -> None:
    assert ExistingWeighIn(AT + offset, weight).matches(FULL) is expected


def test_existing_weigh_in_requires_an_aware_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        ExistingWeighIn(datetime(2026, 7, 1, 11, 30), 75.0)  # noqa: DTZ001


# --- fake ---------------------------------------------------------------------------------


def test_fake_records_uploads_and_reports_them_as_existing() -> None:
    fake = FakeGarminUploader(tz=ZoneInfo("America/New_York"), height_m=1.78)
    fake.resume()

    fake.upload(FULL)

    assert fake.uploaded_grpids == [1]
    assert fake.uploads[0][1].bmi == 23.9
    assert fake.list_existing(date(2026, 7, 1)) == [ExistingWeighIn(AT, 75.75)]
    assert fake.list_existing(date(2026, 7, 2)) == []


def test_fake_lists_existing_by_local_day() -> None:
    # 03:00 UTC on 2 July is 23:00 on 1 July in New York.
    late = ExistingWeighIn(datetime(2026, 7, 2, 3, 0, tzinfo=UTC), 76.0)
    fake = FakeGarminUploader(tz=ZoneInfo("America/New_York"), existing=[late])

    assert fake.list_existing(date(2026, 7, 1)) == [late]
    assert fake.list_existing(date(2026, 7, 2)) == []
    assert fake.days_listed == [date(2026, 7, 1), date(2026, 7, 2)]


def test_fake_raises_configured_upload_errors_then_succeeds() -> None:
    fake = FakeGarminUploader(upload_errors={1: [GarminApiError("boom")]})

    with pytest.raises(GarminApiError, match="boom"):
        fake.upload(FULL)
    fake.upload(FULL)

    assert fake.attempts == [1, 1]
    assert fake.uploaded_grpids == [1]


def test_fake_raises_configured_session_error() -> None:
    fake = FakeGarminUploader(session_error=GarminAuthError("expired"))

    with pytest.raises(GarminAuthError, match="expired"):
        fake.resume()
    with pytest.raises(GarminAuthError):
        fake.login_interactive()
    assert not fake.logged_in
