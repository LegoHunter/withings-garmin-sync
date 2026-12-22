import inspect
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectConsentRequiredError,
    GarminConnectTooManyRequestsError,
)

from withings_scale_sync.garmin.garminconnect_adapter import (
    GarminConnectUploader,
    parse_existing,
    translate_error,
)
from withings_scale_sync.garmin.port import (
    GarminApiError,
    GarminAuthError,
    GarminConsentError,
    GarminUnavailableError,
)
from withings_scale_sync.models import ExistingWeighIn, WeighIn

from .garmin_stub import StubGarmin, http_error, write_tokens

NEW_YORK = ZoneInfo("America/New_York")
SUMMER = WeighIn(
    grpid=1,
    measured_at=datetime(2026, 7, 1, 11, 30, tzinfo=UTC),
    weight_kg=75.75,
    fat_ratio_pct=18.5,
    muscle_mass_kg=58.6,
    bone_mass_kg=3.1,
    hydration_kg=42.2,
    visceral_fat_index=4.0,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture(autouse=True)
def reset_stub() -> Iterator[None]:
    StubGarmin.reset()
    yield
    StubGarmin.reset()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def token_dir(tmp_path: Path) -> Path:
    return tmp_path / "garmin"


def make(token_dir: Path, clock: Clock, **kwargs: Any) -> GarminConnectUploader:
    return GarminConnectUploader(
        token_dir,
        NEW_YORK,
        sleep=clock.sleep,
        monotonic=clock.monotonic,
        garmin_factory=StubGarmin,
        **kwargs,
    )


def resumed(
    token_dir: Path, clock: Clock, **kwargs: Any
) -> tuple[GarminConnectUploader, StubGarmin]:
    write_tokens(token_dir)
    uploader = make(token_dir, clock, **kwargs)
    uploader.resume()
    return uploader, StubGarmin.instances[-1]


# --- session ------------------------------------------------------------------------------


def test_resume_uses_stored_tokens_without_credentials(token_dir: Path, clock: Clock) -> None:
    _, garmin = resumed(token_dir, clock)

    assert garmin.logged_in_with == "tokens"
    assert garmin.email is None
    assert garmin.password is None


def test_resume_without_a_token_file_requires_auth(token_dir: Path, clock: Clock) -> None:
    with pytest.raises(GarminAuthError, match="withings-scale-sync auth garmin"):
        make(token_dir, clock).resume()

    assert StubGarmin.instances == []


def test_resume_with_rejected_tokens_requires_auth(token_dir: Path, clock: Clock) -> None:
    write_tokens(token_dir)
    StubGarmin.token_error = GarminConnectAuthenticationError("DI token refresh failed: 401")

    with pytest.raises(GarminAuthError, match="withings-scale-sync auth garmin"):
        make(token_dir, clock).resume()


@pytest.mark.parametrize(
    "error",
    [
        GarminConnectConnectionError("Login failed: timeout"),
        GarminConnectTooManyRequestsError("Too many login attempts"),
        http_error(503),
    ],
)
def test_resume_when_garmin_is_down_is_not_an_auth_error(
    token_dir: Path, clock: Clock, error: Exception
) -> None:
    write_tokens(token_dir)
    StubGarmin.token_error = error

    with pytest.raises(GarminUnavailableError) as excinfo:
        make(token_dir, clock).resume()

    assert not isinstance(excinfo.value, GarminAuthError)


def test_calls_before_resume_are_refused(token_dir: Path, clock: Clock) -> None:
    uploader = make(token_dir, clock)

    with pytest.raises(GarminAuthError, match="not been resumed"):
        uploader.upload(SUMMER)
    with pytest.raises(GarminAuthError):
        uploader.list_existing(date(2026, 7, 1))


def test_interactive_login_prompts_for_mfa_and_saves_the_session(
    token_dir: Path, clock: Clock
) -> None:
    StubGarmin.needs_mfa = True
    uploader = make(
        token_dir,
        clock,
        prompt_credentials=lambda: ("me@example.com", "hunter2-password"),
        prompt_mfa=lambda: "123456",
    )

    uploader.login_interactive()

    garmin = StubGarmin.instances[-1]
    assert garmin.logged_in_with == "credentials"
    assert garmin.mfa_code == "123456"
    saved = uploader.token_path.read_text()
    assert "fresh-for-me@example.com" in saved
    assert "hunter2-password" not in saved


def test_interactive_login_replaces_an_existing_session(token_dir: Path, clock: Clock) -> None:
    write_tokens(token_dir, marker="old-session")
    uploader = make(token_dir, clock, prompt_credentials=lambda: ("me@example.com", "pw-value"))

    uploader.login_interactive()

    assert StubGarmin.instances[-1].logged_in_with == "credentials"
    assert "fresh-for-me@example.com" in uploader.token_path.read_text()
    assert "old-session" in (token_dir / "garmin_tokens.json.prev").read_text()


def test_failed_interactive_login_keeps_the_existing_session(token_dir: Path, clock: Clock) -> None:
    write_tokens(token_dir, marker="old-session")
    StubGarmin.credential_error = GarminConnectAuthenticationError("401 Unauthorized")
    uploader = make(token_dir, clock, prompt_credentials=lambda: ("me@example.com", "wrong"))

    with pytest.raises(GarminAuthError, match="sign-in failed"):
        uploader.login_interactive()

    assert "old-session" in uploader.token_path.read_text()


def test_interactive_login_saves_explicitly_if_the_library_did_not(
    token_dir: Path, clock: Clock
) -> None:
    StubGarmin.save_after_login = False
    uploader = make(token_dir, clock, prompt_credentials=lambda: ("me@example.com", "pw-value"))

    uploader.login_interactive()

    assert uploader.token_path.exists()


def test_interactive_login_without_prompts_is_refused(token_dir: Path, clock: Clock) -> None:
    with pytest.raises(GarminAuthError, match="terminal"):
        make(token_dir, clock).login_interactive()


def test_no_automatic_relogin_by_default(token_dir: Path, clock: Clock) -> None:
    write_tokens(token_dir)
    StubGarmin.token_error = GarminConnectAuthenticationError("expired")

    with pytest.raises(GarminAuthError):
        make(token_dir, clock).resume()

    assert all(instance.logged_in_with is None for instance in StubGarmin.instances)


def test_optional_automatic_relogin_with_configured_credentials(
    token_dir: Path, clock: Clock
) -> None:
    write_tokens(token_dir, marker="expired-session")
    StubGarmin.token_error = GarminConnectAuthenticationError("expired")
    uploader = make(token_dir, clock, email="me@example.com", password="pw-value")

    uploader.resume()

    assert StubGarmin.instances[-1].logged_in_with == "credentials"
    assert "fresh-for-me@example.com" in uploader.token_path.read_text()
    uploader.upload(SUMMER)


def test_automatic_relogin_that_needs_mfa_requires_manual_auth(
    token_dir: Path, clock: Clock
) -> None:
    write_tokens(token_dir, marker="expired-session")
    StubGarmin.token_error = GarminConnectAuthenticationError("expired")
    StubGarmin.needs_mfa = True
    uploader = make(token_dir, clock, email="me@example.com", password="pw-value")

    with pytest.raises(GarminAuthError, match="Automatic Garmin sign-in failed"):
        uploader.resume()

    assert "expired-session" in uploader.token_path.read_text()


def test_access_token_expiry_is_read_from_the_stored_token(token_dir: Path, clock: Clock) -> None:
    uploader = make(token_dir, clock)
    assert uploader.access_token_expires_at() is None

    write_tokens(token_dir, exp=1_800_000_000)
    assert uploader.access_token_expires_at() == datetime.fromtimestamp(1_800_000_000, tz=UTC)

    uploader.token_path.write_text('{"di_token": "not-a-jwt"}')
    assert uploader.access_token_expires_at() is None


def test_upload_consent_check_and_grant(token_dir: Path, clock: Clock) -> None:
    uploader, _ = resumed(token_dir, clock)
    StubGarmin.consent = False

    assert uploader.has_upload_consent() is False
    uploader.grant_upload_consent()
    assert uploader.has_upload_consent() is True


# --- upload -------------------------------------------------------------------------------


def test_upload_sends_local_timestamp_and_mapped_fields(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock, height_m=1.78)

    uploader.upload(SUMMER)

    assert garmin.uploads == [
        (
            "2026-07-01T07:30:00-04:00",
            {
                "weight": 75.75,
                "percent_fat": 18.5,
                "percent_hydration": 55.71,
                "bone_mass": 3.1,
                "muscle_mass": 58.6,
                "visceral_fat_rating": 4.0,
                "bmi": 23.9,
            },
        )
    ]


@pytest.mark.parametrize(
    ("utc", "expected"),
    [
        (datetime(2026, 12, 1, 11, 30, tzinfo=UTC), "2026-12-01T06:30:00-05:00"),
        # 03:00 UTC is still the previous evening in New York.
        (datetime(2026, 7, 2, 3, 0, tzinfo=UTC), "2026-07-01T23:00:00-04:00"),
        # Either side of the DST changes on 2026-03-08 and 2026-11-01.
        (datetime(2026, 3, 8, 6, 59, tzinfo=UTC), "2026-03-08T01:59:00-05:00"),
        (datetime(2026, 3, 8, 7, 0, tzinfo=UTC), "2026-03-08T03:00:00-04:00"),
        (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), "2026-11-01T01:30:00-04:00"),
        (datetime(2026, 11, 1, 6, 30, tzinfo=UTC), "2026-11-01T01:30:00-05:00"),
    ],
)
def test_upload_timestamp_is_dst_aware(
    token_dir: Path, clock: Clock, utc: datetime, expected: str
) -> None:
    uploader, garmin = resumed(token_dir, clock)

    uploader.upload(WeighIn(grpid=1, measured_at=utc, weight_kg=80))

    timestamp = garmin.uploads[0][0]
    assert timestamp == expected
    assert timestamp is not None
    assert datetime.fromisoformat(timestamp) == utc


def test_weight_only_mode(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock, include_body_composition=False)

    uploader.upload(SUMMER)

    fields = garmin.uploads[0][1]
    assert fields["weight"] == 75.75
    assert all(value is None for name, value in fields.items() if name != "weight")


def test_uploads_are_throttled_to_one_per_interval(token_dir: Path, clock: Clock) -> None:
    uploader, _ = resumed(token_dir, clock)

    uploader.upload(SUMMER)
    clock.now += 0.25
    uploader.upload(SUMMER)
    clock.now += 5
    uploader.upload(SUMMER)

    assert clock.sleeps == [0.75]


def test_backfill_interval(token_dir: Path, clock: Clock) -> None:
    uploader, _ = resumed(token_dir, clock, min_interval=3.0)

    uploader.upload(SUMMER)
    uploader.upload(SUMMER)

    assert clock.sleeps == [3.0]


@pytest.mark.parametrize(
    "rate_limited", [http_error(429), GarminConnectTooManyRequestsError("Rate limit exceeded")]
)
def test_rate_limit_is_retried_with_backoff(
    token_dir: Path, clock: Clock, rate_limited: Exception
) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [rate_limited, rate_limited, {}]

    uploader.upload(SUMMER)

    assert len(garmin.uploads) == 3
    assert clock.sleeps == [5.0, 15.0]


def test_rate_limit_gives_up_after_three_attempts(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [http_error(429)] * 3

    with pytest.raises(GarminUnavailableError, match="rate-limiting"):
        uploader.upload(SUMMER)

    assert len(garmin.uploads) == 3


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_session_on_upload_is_an_auth_error(
    token_dir: Path, clock: Clock, status: int
) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [http_error(status)]

    with pytest.raises(GarminAuthError, match="withings-scale-sync auth garmin"):
        uploader.upload(SUMMER)

    assert len(garmin.uploads) == 1


def test_missing_upload_consent_is_reported_clearly(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    consent = GarminConnectConsentRequiredError("API Error 412")
    consent.reason_code = 2
    garmin.upload_results = [consent]

    with pytest.raises(GarminConsentError, match="upload consent"):
        uploader.upload(SUMMER)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(500), GarminUnavailableError),
        (http_error(400), GarminApiError),
        (http_error(409), GarminApiError),
        (GarminConnectConnectionError("Connection error"), GarminUnavailableError),
        (ConnectionResetError("reset"), GarminUnavailableError),
        (ValueError("weight must be positive"), GarminApiError),
    ],
)
def test_other_upload_failures_are_not_retried(
    token_dir: Path, clock: Clock, error: Exception, expected: type[Exception]
) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [error]

    with pytest.raises(expected) as excinfo:
        uploader.upload(SUMMER)

    assert type(excinfo.value) is expected
    assert len(garmin.uploads) == 1


def test_import_failure_reported_in_a_successful_response(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [
        {"detailedImportResult": {"failures": [{"messages": [{"content": "Bad FIT file"}]}]}}
    ]

    with pytest.raises(GarminApiError, match="Bad FIT file"):
        uploader.upload(SUMMER)


def test_successful_import_result_is_accepted(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.upload_results = [{"detailedImportResult": {"failures": [], "successes": [{}]}}]

    uploader.upload(SUMMER)


def test_translate_error_passes_through_our_own_errors() -> None:
    error = GarminApiError("already ours")

    assert translate_error(error) is error


# --- existing weigh-ins -------------------------------------------------------------------


def test_list_existing_parses_grams_and_gmt_milliseconds(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.weigh_ins["2026-07-01"] = {
        "startDate": "2026-07-01",
        "endDate": "2026-07-01",
        "dateWeightList": [
            {
                "samplePk": 1,
                "date": 1782891000000,
                "calendarDate": "2026-07-01",
                "weight": 75750.0,
                "sourceType": "INDEX_SCALE",
                "timestampGMT": 1782905400000,
            },
            {"samplePk": 2, "weight": None, "timestampGMT": 1782905500000},
        ],
        "totalAverage": {},
    }

    existing = uploader.list_existing(date(2026, 7, 1))

    assert garmin.days_requested == ["2026-07-01"]
    assert existing == [ExistingWeighIn(datetime(2026, 7, 1, 11, 30, tzinfo=UTC), 75.75)]


def test_list_existing_with_no_entries(token_dir: Path, clock: Clock) -> None:
    uploader, _ = resumed(token_dir, clock)

    assert uploader.list_existing(date(2026, 7, 1)) == []
    assert parse_existing({"dateWeightList": None}) == []


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"dateWeightList": "nope"},
        {"dateWeightList": ["nope"]},
        {"dateWeightList": [{"weight": 75750.0}]},
        {"dateWeightList": [{"weight": "75750", "timestampGMT": 1782905400000}]},
    ],
)
def test_unexpected_weigh_in_shape_fails_loudly(payload: Any) -> None:
    with pytest.raises(GarminApiError):
        parse_existing(payload)


def test_list_existing_errors_are_translated(token_dir: Path, clock: Clock) -> None:
    uploader, garmin = resumed(token_dir, clock)
    garmin.weigh_ins["2026-07-01"] = GarminConnectAuthenticationError("Authentication failed")

    with pytest.raises(GarminAuthError):
        uploader.list_existing(date(2026, 7, 1))


def test_repr_shows_no_credentials(token_dir: Path, clock: Clock) -> None:
    uploader = make(token_dir, clock, email="me@example.com", password="pw-value")

    assert "pw-value" not in repr(uploader)
    assert "me@example.com" not in repr(uploader)


# --- the real library ---------------------------------------------------------------------


def test_installed_library_still_has_the_interface_the_adapter_uses() -> None:
    """Fails after a `garminconnect` upgrade that changes what the adapter relies on."""
    init = inspect.signature(Garmin.__init__).parameters
    assert list(init)[1:3] == ["email", "password"]
    assert "prompt_mfa" in init

    assert "tokenstore" in inspect.signature(Garmin.login).parameters

    upload = inspect.signature(Garmin.add_body_composition).parameters
    assert list(upload)[1] == "timestamp"
    for name in (
        "weight",
        "percent_fat",
        "percent_hydration",
        "bone_mass",
        "muscle_mass",
        "visceral_fat_rating",
        "bmi",
    ):
        assert name in upload

    assert list(inspect.signature(Garmin.get_daily_weigh_ins).parameters) == ["self", "cdate"]
    assert callable(Garmin.has_upload_consent)
    assert callable(Garmin.grant_upload_consent)


def test_real_library_can_be_constructed_without_credentials_or_network() -> None:
    garmin = Garmin()

    assert callable(garmin.client.dump)
