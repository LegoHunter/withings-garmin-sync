"""``GarminUploader`` implemented with the ``garminconnect`` library.

This is the only module that imports ``garminconnect``. Written against version 0.3.22; the
behaviour relied on here was read from that version's source:

- ``Garmin.login(tokenstore=<dir>)`` loads ``<dir>/garmin_tokens.json``, refreshes the access
  token when needed and writes rotated tokens back to the same file. With no stored tokens it
  signs in with email and password, calling ``prompt_mfa`` if Garmin asks for a code.
- ``Garmin.add_body_composition(timestamp, weight, ...)`` builds a FIT weight file and uploads
  it. It does not translate errors or retry, so that is done here.
- ``Garmin.get_daily_weigh_ins("YYYY-MM-DD")`` returns ``{"dateWeightList": [...]}``.
- Garmin refuses uploads (HTTP 412) until the account has granted "upload consent".
"""

import base64
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from garminconnect import (
    Garmin,
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectConsentRequiredError,
    GarminConnectTooManyRequestsError,
)

from withings_scale_sync.garmin.port import (
    NORMAL_INTERVAL_SECONDS,
    GarminApiError,
    GarminAuthError,
    GarminConsentError,
    GarminError,
    GarminUnavailableError,
    body_composition,
)
from withings_scale_sync.models import ExistingWeighIn, WeighIn

TOKEN_FILE_NAME = "garmin_tokens.json"  # noqa: S105 - a file name chosen by the library
MAX_RATE_LIMIT_ATTEMPTS = 3
RATE_LIMIT_BACKOFF_SECONDS = (5.0, 15.0)

REAUTH_HINT = "Run `withings-scale-sync auth garmin`."
CONSENT_HINT = (
    "The Garmin account has not granted upload consent, so Garmin refuses uploaded data. "
    "Run `withings-scale-sync auth garmin` to grant it, or agree to it in Garmin Connect."
)

log = logging.getLogger(__name__)


def _describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {str(exc)[:300]}"


def _status_code(exc: BaseException) -> int | None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


def _is_rate_limit(exc: BaseException) -> bool:
    return isinstance(exc, GarminConnectTooManyRequestsError) or _status_code(exc) == 429


def translate_error(exc: Exception) -> GarminError:
    """Map anything the library raises to one of this project's Garmin errors."""
    if isinstance(exc, GarminError):
        return exc
    status = _status_code(exc)
    if isinstance(exc, GarminConnectConsentRequiredError):
        return GarminConsentError(CONSENT_HINT)
    if isinstance(exc, GarminConnectAuthenticationError) or status in (401, 403):
        return GarminAuthError(
            f"Garmin rejected the stored session ({_describe(exc)}). {REAUTH_HINT}"
        )
    if _is_rate_limit(exc):
        return GarminUnavailableError(f"Garmin is rate-limiting requests ({_describe(exc)})")
    if status is not None and status >= 500:
        return GarminUnavailableError(f"Garmin server error ({_describe(exc)})")
    if status is not None:
        return GarminApiError(f"Garmin refused the request ({_describe(exc)})")
    if isinstance(exc, GarminConnectConnectionError | OSError) or type(exc).__module__.split(".")[
        0
    ] in ("curl_cffi", "requests", "urllib3"):
        return GarminUnavailableError(f"Could not reach Garmin ({_describe(exc)})")
    return GarminApiError(f"Garmin call failed ({_describe(exc)})")


def _jwt_expiry(token: str) -> datetime | None:
    try:
        payload_b64 = token.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(payload_b64 + "=" * (-len(payload_b64) % 4)))
        return datetime.fromtimestamp(float(payload["exp"]), tz=UTC)
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def parse_existing(payload: Any) -> list[ExistingWeighIn]:
    """Read ``get_daily_weigh_ins`` output: weight in grams, timestamps in epoch milliseconds."""
    if not isinstance(payload, dict):
        raise GarminApiError("Garmin weigh-in list is not an object")
    entries = payload.get("dateWeightList") or []
    if not isinstance(entries, list):
        raise GarminApiError("Garmin weigh-in list has an unexpected shape")
    existing = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise GarminApiError("Garmin weigh-in entry is not an object")
        grams = entry.get("weight")
        if grams is None:
            continue
        # `timestampGMT` is the instant in UTC; `date` is the same instant shifted to local time.
        millis = entry.get("timestampGMT")
        if not isinstance(grams, int | float) or not isinstance(millis, int | float):
            # Fail loudly: a silent skip here would switch duplicate protection off.
            raise GarminApiError("Garmin weigh-in entry has no usable weight or timestampGMT")
        existing.append(
            ExistingWeighIn(
                measured_at=datetime.fromtimestamp(millis / 1000, tz=UTC), weight_kg=grams / 1000
            )
        )
    return existing


class GarminConnectUploader:
    def __init__(
        self,
        token_dir: Path,
        tz: ZoneInfo,
        *,
        include_body_composition: bool = True,
        height_m: float | None = None,
        min_interval: float = NORMAL_INTERVAL_SECONDS,
        email: str | None = None,
        password: str | None = None,
        prompt_credentials: Callable[[], tuple[str, str]] | None = None,
        prompt_mfa: Callable[[], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        garmin_factory: Callable[..., Any] | None = None,
    ) -> None:
        self._token_dir = token_dir
        self._tz = tz
        self._include_body_composition = include_body_composition
        self._height_m = height_m
        self._min_interval = min_interval
        self._email = email
        self._password = password
        self._prompt_credentials = prompt_credentials
        self._prompt_mfa = prompt_mfa
        self._sleep = sleep
        self._monotonic = monotonic
        self._factory: Callable[..., Any] = garmin_factory or Garmin
        self._garmin: Any = None
        self._last_upload_at: float | None = None

    @property
    def token_path(self) -> Path:
        return self._token_dir / TOKEN_FILE_NAME

    def __repr__(self) -> str:
        return f"GarminConnectUploader(token_dir={str(self._token_dir)!r})"

    # --- session ----------------------------------------------------------------------------

    def _sign_in(self, email: str, password: str, prompt_mfa: Callable[[], str] | None) -> Any:
        """Sign in with credentials and store fresh tokens, keeping the old file on failure."""
        previous = self.token_path.with_name(TOKEN_FILE_NAME + ".prev")
        had_tokens = self.token_path.exists()
        if had_tokens:
            # With a token file present the library would reuse it instead of signing in.
            os.replace(self.token_path, previous)
        try:
            garmin = self._factory(email, password, prompt_mfa=prompt_mfa)
            garmin.login(tokenstore=str(self._token_dir))
            if not self.token_path.exists():
                # The library ignores errors when it saves after login. Save again, loudly.
                garmin.client.dump(str(self._token_dir))
        except Exception as exc:
            if had_tokens:
                with contextlib.suppress(OSError):
                    os.replace(previous, self.token_path)
            if isinstance(exc, GarminConnectAuthenticationError):
                raise GarminAuthError(f"Garmin sign-in failed ({_describe(exc)})") from exc
            raise translate_error(exc) from exc
        return garmin

    def login_interactive(self) -> None:
        if self._prompt_credentials is None:
            raise GarminAuthError("Interactive Garmin sign-in needs a terminal.")
        email, password = self._prompt_credentials()
        self._garmin = self._sign_in(email, password, self._prompt_mfa)
        log.info("garmin.login.ok", extra=self._session_fields())

    def resume(self) -> None:
        try:
            if not self.token_path.exists():
                raise GarminAuthError(f"Garmin has not been signed in yet. {REAUTH_HINT}")
            garmin = self._factory()
            try:
                garmin.login(tokenstore=str(self._token_dir))
            except Exception as exc:
                raise translate_error(exc) from exc
        except GarminAuthError as exc:
            if isinstance(exc, GarminConsentError) or not (self._email and self._password):
                raise
            # Optional and discouraged (DESIGN.md §7.2): one unattended sign-in, no MFA.
            log.warning("garmin.relogin.attempt", extra={"reason": type(exc).__name__})
            try:
                garmin = self._sign_in(self._email, self._password, None)
            except GarminError as relogin_error:
                raise GarminAuthError(
                    f"Automatic Garmin sign-in failed ({relogin_error}). {REAUTH_HINT}"
                ) from relogin_error
        self._garmin = garmin
        log.info("garmin.session.resumed", extra=self._session_fields())

    def _require_session(self) -> Any:
        if self._garmin is None:
            raise GarminAuthError("Garmin session has not been resumed.")
        return self._garmin

    def access_token_expires_at(self) -> datetime | None:
        """Expiry of the stored access token, or ``None`` if unknown.

        The library refreshes the access token by itself. How long the refresh token lasts is
        not exposed, so this is not the date by which a new sign-in is needed.
        """
        try:
            document = json.loads(self.token_path.read_text(encoding="utf-8"))
            return _jwt_expiry(str(document["di_token"]))
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _session_fields(self) -> dict[str, Any]:
        expires_at = self.access_token_expires_at()
        return {"access_token_expires_at": None if expires_at is None else expires_at.isoformat()}

    def has_upload_consent(self) -> bool:
        try:
            return bool(self._require_session().has_upload_consent())
        except Exception as exc:
            raise translate_error(exc) from exc

    def grant_upload_consent(self) -> None:
        try:
            self._require_session().grant_upload_consent()
        except Exception as exc:
            raise translate_error(exc) from exc

    # --- data -------------------------------------------------------------------------------

    def _throttle(self) -> None:
        if self._last_upload_at is not None:
            wait = self._min_interval - (self._monotonic() - self._last_upload_at)
            if wait > 0:
                self._sleep(wait)
        self._last_upload_at = self._monotonic()

    def upload(self, weigh_in: WeighIn) -> None:
        garmin = self._require_session()
        fields = body_composition(
            weigh_in,
            include_body_composition=self._include_body_composition,
            height_m=self._height_m,
        )
        # An aware timestamp in the measurement's local zone; the library keeps the offset.
        timestamp = weigh_in.local_time(self._tz).isoformat()
        for attempt in range(1, MAX_RATE_LIMIT_ATTEMPTS + 1):
            self._throttle()
            try:
                result = garmin.add_body_composition(
                    timestamp,
                    weight=fields.weight,
                    percent_fat=fields.percent_fat,
                    percent_hydration=fields.percent_hydration,
                    bone_mass=fields.bone_mass,
                    muscle_mass=fields.muscle_mass,
                    visceral_fat_rating=fields.visceral_fat_rating,
                    bmi=fields.bmi,
                )
            except Exception as exc:
                if _is_rate_limit(exc) and attempt < MAX_RATE_LIMIT_ATTEMPTS:
                    delay = RATE_LIMIT_BACKOFF_SECONDS[attempt - 1]
                    log.warning(
                        "garmin.upload.rate_limited",
                        extra={"grpid": weigh_in.grpid, "attempt": attempt, "retry_in_s": delay},
                    )
                    self._sleep(delay)
                    continue
                raise translate_error(exc) from exc
            self._check_import_result(result)
            return

    @staticmethod
    def _check_import_result(result: Any) -> None:
        """Garmin can answer 2xx and still report that it did not import the file."""
        if not isinstance(result, dict):
            return
        detail = result.get("detailedImportResult")
        failures = detail.get("failures") if isinstance(detail, dict) else None
        if failures:
            raise GarminApiError(f"Garmin did not import the weigh-in: {str(failures)[:300]}")

    def list_existing(self, day: date) -> list[ExistingWeighIn]:
        garmin = self._require_session()
        try:
            payload = garmin.get_daily_weigh_ins(day.isoformat())
        except Exception as exc:
            raise translate_error(exc) from exc
        return parse_existing(payload)
