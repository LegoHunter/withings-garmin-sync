"""The seam between the sync engine and whatever library talks to Garmin (DESIGN.md §5.3).

Nothing outside ``garminconnect_adapter.py`` imports the Garmin library, so replacing it when
Garmin next changes its sign-in is a contained change.
"""

from dataclasses import dataclass
from datetime import date
from typing import Protocol

from withings_scale_sync.models import ExistingWeighIn, WeighIn

#: Minimum seconds between uploads: routine runs, and the gentler pace used for backfill.
NORMAL_INTERVAL_SECONDS = 1.0
BACKFILL_INTERVAL_SECONDS = 3.0


class GarminError(Exception):
    """Base class for everything raised by the Garmin code."""


class GarminAuthError(GarminError):
    """The stored Garmin session cannot be used (exit code 21).

    Fixed by ``withings-scale-sync auth garmin``.
    """


class GarminConsentError(GarminAuthError):
    """The Garmin account has not granted upload consent, so every upload would be refused."""


class GarminApiError(GarminError):
    """Garmin refused or failed one request. Other weigh-ins may still succeed."""


class GarminUnavailableError(GarminApiError):
    """A transient failure: network error, HTTP 5xx, or still rate-limited after retries."""


class GarminUploader(Protocol):
    def login_interactive(self) -> None:
        """Sign in with email, password and MFA, and store the session. Used by `auth garmin`."""

    def resume(self) -> None:
        """Load the stored session. Raises ``GarminAuthError`` if it is missing or rejected."""

    def upload(self, weigh_in: WeighIn) -> None:
        """Upload one weigh-in. Raises ``GarminAuthError`` or ``GarminApiError``."""

    def list_existing(self, day: date) -> list[ExistingWeighIn]:
        """Weigh-ins Garmin already holds for a local calendar day."""


@dataclass(frozen=True, slots=True)
class BodyComposition:
    """The values sent to Garmin for one weigh-in. Masses in kg; ``None`` means not sent."""

    weight: float
    percent_fat: float | None = None
    percent_hydration: float | None = None
    bone_mass: float | None = None
    muscle_mass: float | None = None
    visceral_fat_rating: float | None = None
    bmi: float | None = None

    def sent_fields(self) -> list[str]:
        """Names of the values that are present, for the ``weighin.uploaded`` log event."""
        return [name for name in self.__dataclass_fields__ if getattr(self, name) is not None]


def _rounded(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def body_composition(
    weigh_in: WeighIn, *, include_body_composition: bool = True, height_m: float | None = None
) -> BodyComposition:
    """Map a weigh-in to Garmin's fields (DESIGN.md §6.1).

    BMI needs only weight and height, so it is sent even when body composition is switched off.
    Basal/active metabolic rate, metabolic age and physique rating are never sent: Withings
    does not provide them.
    """
    bmi = _rounded(weigh_in.bmi(height_m), 1)
    if not include_body_composition:
        return BodyComposition(weight=round(weigh_in.weight_kg, 2), bmi=bmi)
    visceral = weigh_in.visceral_fat_index
    return BodyComposition(
        weight=round(weigh_in.weight_kg, 2),
        percent_fat=_rounded(weigh_in.percent_fat),
        percent_hydration=_rounded(weigh_in.percent_hydration),
        bone_mass=_rounded(weigh_in.bone_mass_kg),
        muscle_mass=_rounded(weigh_in.muscle_mass_kg),
        # Garmin stores the rating as a whole number.
        visceral_fat_rating=None if visceral is None else float(round(visceral)),
        bmi=bmi,
    )
