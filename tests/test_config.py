from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from withings_scale_sync.config import ConfigError, load_settings

CLIENT_SECRET = "s3cr3t-client-value"


@pytest.fixture
def required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", CLIENT_SECRET)


@pytest.mark.usefixtures("required")
def test_defaults() -> None:
    settings = load_settings()

    assert settings.withings_redirect_uri == "http://localhost:8765/callback"
    assert settings.data_dir == Path("/data")
    assert settings.tz == "America/New_York"
    assert settings.sync_start_date is None
    assert settings.lookback_overlap_hours == 24
    assert settings.height_m is None
    assert settings.sync_body_composition is True
    assert settings.sync_manual_entries is True
    assert settings.garmin_dedup_check is True
    assert (settings.weight_min_kg, settings.weight_max_kg) == (30, 300)
    assert (settings.fat_min_pct, settings.fat_max_pct) == (2, 70)
    assert settings.max_attempts == 10
    assert settings.healthcheck_url is None
    assert settings.log_level == "INFO"
    assert settings.log_format == "json"


@pytest.mark.usefixtures("required")
def test_values_are_read_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATA_DIR", "/tmp/scale")  # noqa: S108
    monkeypatch.setenv("TZ", "Europe/Paris")
    monkeypatch.setenv("SYNC_START_DATE", "2026-06-22")
    monkeypatch.setenv("HEIGHT_M", "1.78")
    monkeypatch.setenv("SYNC_MANUAL_ENTRIES", "false")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("LOG_FORMAT", "TEXT")

    settings = load_settings()

    assert settings.sync_start_date == date(2026, 6, 22)
    assert settings.zone.key == "Europe/Paris"
    assert settings.height_m == 1.78
    assert settings.sync_manual_entries is False
    assert settings.log_level == "DEBUG"
    assert settings.log_format == "text"
    assert settings.ledger_path == Path("/tmp/scale/withings-scale-sync.db")  # noqa: S108
    assert settings.lock_path == Path("/tmp/scale/.lock")  # noqa: S108
    assert settings.withings_tokens_path == Path("/tmp/scale/withings/tokens.json")  # noqa: S108
    assert settings.garmin_dir == Path("/tmp/scale/garmin")  # noqa: S108


@pytest.mark.usefixtures("required")
def test_empty_variables_fall_back_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEIGHT_M", "")
    monkeypatch.setenv("HEALTHCHECK_URL", "")

    settings = load_settings()

    assert settings.height_m is None
    assert settings.healthcheck_url is None


def test_missing_required_variables_are_named() -> None:
    with pytest.raises(ConfigError) as excinfo:
        load_settings()

    message = str(excinfo.value)
    assert "WITHINGS_CLIENT_ID" in message
    assert "WITHINGS_CLIENT_SECRET" in message


@pytest.mark.usefixtures("required")
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("TZ", "Mars/Olympus_Mons"),
        ("SYNC_START_DATE", "22/06/2026"),
        ("HEIGHT_M", "178"),
        ("LOG_FORMAT", "xml"),
        ("LOG_LEVEL", "LOUD"),
        ("MAX_ATTEMPTS", "0"),
        ("LOOKBACK_OVERLAP_HOURS", "-1"),
        ("GARMIN_DEDUP_CHECK", "maybe"),
    ],
)
def test_invalid_values_are_rejected(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)

    with pytest.raises(ConfigError, match=name):
        load_settings()


@pytest.mark.usefixtures("required")
def test_weight_bounds_must_be_ordered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEIGHT_MIN_KG", "300")
    monkeypatch.setenv("WEIGHT_MAX_KG", "30")

    with pytest.raises(ConfigError, match="WEIGHT_MIN_KG must be less than WEIGHT_MAX_KG"):
        load_settings()


@pytest.mark.usefixtures("required")
def test_error_message_does_not_contain_secret_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_ATTEMPTS", "not-a-number")

    with pytest.raises(ConfigError) as excinfo:
        load_settings()

    assert CLIENT_SECRET not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


@pytest.mark.usefixtures("required")
def test_effective_start_date_defaults_to_seven_days_ago_in_local_time() -> None:
    settings = load_settings()
    # 03:00 UTC on 1 July is still 30 June in New York.
    now = datetime(2026, 7, 1, 3, 0, tzinfo=UTC)

    assert settings.effective_start_date(now) == date(2026, 6, 23)


@pytest.mark.usefixtures("required")
def test_effective_start_date_uses_the_configured_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SYNC_START_DATE", "2026-06-22")

    assert load_settings().effective_start_date(datetime.now(UTC)) == date(2026, 6, 22)


@pytest.mark.usefixtures("required")
def test_secrets_are_masked_and_listed_for_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEALTHCHECK_URL", "https://hc.example/ping/abc-123")
    monkeypatch.setenv("GARMIN_PASSWORD", "hunter2-password")

    settings = load_settings()

    assert CLIENT_SECRET not in repr(settings)
    assert sorted(settings.secret_values()) == sorted(
        ["client-id-value", CLIENT_SECRET, "https://hc.example/ping/abc-123", "hunter2-password"]
    )


@pytest.mark.usefixtures("required")
def test_summary_leaves_out_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEALTHCHECK_URL", "https://hc.example/ping/abc-123")

    summary = load_settings().summary()

    assert summary["tz"] == "America/New_York"
    assert summary["healthcheck_enabled"] is True
    assert not {"withings_client_secret", "withings_client_id", "healthcheck_url"} & set(summary)
    assert "abc-123" not in str(summary)
    assert CLIENT_SECRET not in str(summary)


def test_summary_leaves_out_secret_settings_that_are_not_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "abc-123")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", CLIENT_SECRET)

    summary = load_settings().summary()

    # Their names would otherwise be shown with a redaction marker, as if they held a value.
    assert not {"healthcheck_url", "garmin_password", "garmin_email"} & set(summary)
    assert summary["healthcheck_enabled"] is False
    assert summary["garmin_auto_login"] is False
