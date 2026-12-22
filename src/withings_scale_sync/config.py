"""Settings loaded from environment variables (DESIGN.md §9)."""

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self, get_args
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_START_LOOKBACK_DAYS = 7


class ConfigError(Exception):
    """The environment does not hold a valid configuration. The CLI exits with code 2."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore", frozen=True)

    withings_client_id: SecretStr
    withings_client_secret: SecretStr
    withings_redirect_uri: str = "http://localhost:8765/callback"

    data_dir: Path = Path("/data")
    tz: str = "America/New_York"
    sync_start_date: date | None = None
    lookback_overlap_hours: int = Field(default=24, ge=0)
    height_m: float | None = Field(default=None, gt=0.5, lt=2.8)

    sync_body_composition: bool = True
    sync_manual_entries: bool = True
    garmin_dedup_check: bool = True

    weight_min_kg: float = Field(default=30, gt=0)
    weight_max_kg: float = Field(default=300, gt=0)
    # Not in the DESIGN.md §9 table; §6.1 asks for the body fat bounds to be configurable too.
    fat_min_pct: float = Field(default=2, ge=0, le=100)
    fat_max_pct: float = Field(default=70, ge=0, le=100)
    max_attempts: int = Field(default=10, ge=1)

    healthcheck_url: SecretStr | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    garmin_email: SecretStr | None = None
    garmin_password: SecretStr | None = None

    @field_validator("tz")
    @classmethod
    def _tz_must_exist(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper(cls, value: Any) -> Any:
        return value.upper() if isinstance(value, str) else value

    @field_validator("log_format", mode="before")
    @classmethod
    def _lower(cls, value: Any) -> Any:
        return value.lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _bounds_are_ordered(self) -> Self:
        if self.weight_min_kg >= self.weight_max_kg:
            raise ValueError("WEIGHT_MIN_KG must be less than WEIGHT_MAX_KG")
        if self.fat_min_pct >= self.fat_max_pct:
            raise ValueError("FAT_MIN_PCT must be less than FAT_MAX_PCT")
        return self

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.tz)

    @property
    def ledger_path(self) -> Path:
        return self.data_dir / "withings-scale-sync.db"

    @property
    def lock_path(self) -> Path:
        return self.data_dir / ".lock"

    @property
    def withings_tokens_path(self) -> Path:
        return self.data_dir / "withings" / "tokens.json"

    @property
    def garmin_dir(self) -> Path:
        return self.data_dir / "garmin"

    def effective_start_date(self, now: datetime) -> date:
        """Earliest date for the first-ever run: SYNC_START_DATE, or 7 days before ``now``."""
        if self.sync_start_date is not None:
            return self.sync_start_date
        return now.astimezone(self.zone).date() - timedelta(days=DEFAULT_START_LOOKBACK_DAYS)

    def secret_values(self) -> list[str]:
        """Every secret held here, for the log redaction filter."""
        return [
            value.get_secret_value()
            for value in self.__dict__.values()
            if isinstance(value, SecretStr)
        ]

    def summary(self) -> dict[str, Any]:
        """Configuration for the ``run.start`` log event, with secrets left out."""
        secret_fields = {
            name
            for name, field in type(self).model_fields.items()
            if field.annotation is SecretStr or SecretStr in get_args(field.annotation)
        }
        # Secret settings are left out whether or not they are set, so that the log does not
        # show a redaction marker for a value that was never given.
        return {
            name: str(value) if isinstance(value, Path | date) else value
            for name, value in self.__dict__.items()
            if name not in secret_fields
        } | {
            "healthcheck_enabled": self.healthcheck_url is not None,
            "garmin_auto_login": self.garmin_email is not None and self.garmin_password is not None,
        }


def load_settings() -> Settings:
    """Read and validate the environment. Raises ``ConfigError`` naming each bad variable."""
    try:
        return Settings()
    except ValidationError as exc:
        problems = []
        # include_input=False keeps secret values out of the message.
        for error in exc.errors(include_input=False, include_url=False):
            name = ".".join(str(part) for part in error["loc"]).upper()
            problems.append(f"{name}: {error['msg']}" if name else error["msg"])
        raise ConfigError("Invalid configuration:\n  " + "\n  ".join(problems)) from None
