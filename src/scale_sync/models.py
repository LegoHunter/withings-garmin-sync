"""Domain objects shared by the Withings, Garmin and ledger code."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo


class SyncStatus(StrEnum):
    """Ledger status of a weigh-in (DESIGN.md §5.5)."""

    SYNCED = "synced"
    FAILED = "failed"
    SKIPPED = "skipped"


class SkipReason(StrEnum):
    IMPLAUSIBLE = "implausible"
    MANUAL_ENTRY = "manual_entry"
    DUPLICATE_IN_GARMIN = "duplicate_in_garmin"


@dataclass(frozen=True, slots=True)
class WeighIn:
    """One Withings measurement group that contains a weight. All masses are in kg."""

    grpid: int
    measured_at: datetime
    weight_kg: float
    fat_ratio_pct: float | None = None
    fat_mass_kg: float | None = None
    fat_free_mass_kg: float | None = None
    muscle_mass_kg: float | None = None
    bone_mass_kg: float | None = None
    hydration_kg: float | None = None
    visceral_fat_index: float | None = None
    source_attrib: int | None = None

    def __post_init__(self) -> None:
        if self.measured_at.tzinfo is None or self.measured_at.utcoffset() is None:
            raise ValueError("measured_at must be timezone-aware")
        if self.weight_kg <= 0:
            raise ValueError("weight_kg must be positive")
        object.__setattr__(self, "measured_at", self.measured_at.astimezone(UTC))

    @property
    def percent_fat(self) -> float | None:
        """Body fat %, taken from Withings or derived from fat mass when the ratio is missing."""
        if self.fat_ratio_pct is not None:
            return self.fat_ratio_pct
        if self.fat_mass_kg is not None:
            return self.fat_mass_kg / self.weight_kg * 100
        return None

    @property
    def percent_hydration(self) -> float | None:
        if self.hydration_kg is None:
            return None
        return self.hydration_kg / self.weight_kg * 100

    def bmi(self, height_m: float | None) -> float | None:
        if height_m is None:
            return None
        return self.weight_kg / (height_m * height_m)

    def local_time(self, tz: ZoneInfo) -> datetime:
        return self.measured_at.astimezone(tz)


@dataclass(frozen=True, slots=True)
class ExistingWeighIn:
    """A weigh-in already present in Garmin Connect, used for duplicate protection."""

    measured_at: datetime
    weight_kg: float

    def __post_init__(self) -> None:
        if self.measured_at.tzinfo is None or self.measured_at.utcoffset() is None:
            raise ValueError("measured_at must be timezone-aware")
        object.__setattr__(self, "measured_at", self.measured_at.astimezone(UTC))

    def matches(
        self,
        weigh_in: WeighIn,
        *,
        time_tolerance: timedelta = timedelta(minutes=2),
        weight_tolerance_kg: float = 0.05,
    ) -> bool:
        """True if this is the same weigh-in: within 2 minutes and 0.05 kg by default."""
        return (
            abs(self.measured_at - weigh_in.measured_at) <= time_tolerance
            # A hair of slack so values exactly at the tolerance survive float rounding.
            and abs(self.weight_kg - weigh_in.weight_kg) <= weight_tolerance_kg + 1e-9
        )
