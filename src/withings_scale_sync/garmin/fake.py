"""In-memory Garmin uploader for unit tests and ``--dry-run``. Makes no network calls."""

from dataclasses import dataclass, field
from datetime import date
from zoneinfo import ZoneInfo

from withings_scale_sync.garmin.port import BodyComposition, GarminError, body_composition
from withings_scale_sync.models import ExistingWeighIn, WeighIn


@dataclass
class FakeGarminUploader:
    tz: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    include_body_composition: bool = True
    height_m: float | None = None
    #: Weigh-ins Garmin "already has" before anything is uploaded.
    existing: list[ExistingWeighIn] = field(default_factory=list)
    #: Raised by ``resume``/``login_interactive`` when set.
    session_error: GarminError | None = None
    #: grpid -> errors to raise on successive upload attempts of that weigh-in.
    upload_errors: dict[int, list[GarminError]] = field(default_factory=dict)

    uploads: list[tuple[WeighIn, BodyComposition]] = field(default_factory=list, init=False)
    attempts: list[int] = field(default_factory=list, init=False)
    days_listed: list[date] = field(default_factory=list, init=False)
    logged_in: bool = field(default=False, init=False)

    def login_interactive(self) -> None:
        self.resume()

    def resume(self) -> None:
        if self.session_error is not None:
            raise self.session_error
        self.logged_in = True

    def upload(self, weigh_in: WeighIn) -> None:
        self.attempts.append(weigh_in.grpid)
        errors = self.upload_errors.get(weigh_in.grpid)
        if errors:
            raise errors.pop(0)
        fields = body_composition(
            weigh_in,
            include_body_composition=self.include_body_composition,
            height_m=self.height_m,
        )
        self.uploads.append((weigh_in, fields))

    def list_existing(self, day: date) -> list[ExistingWeighIn]:
        self.days_listed.append(day)
        uploaded = [ExistingWeighIn(w.measured_at, fields.weight) for w, fields in self.uploads]
        return [
            entry
            for entry in [*self.existing, *uploaded]
            if entry.measured_at.astimezone(self.tz).date() == day
        ]

    @property
    def uploaded_grpids(self) -> list[int]:
        return [weigh_in.grpid for weigh_in, _ in self.uploads]
