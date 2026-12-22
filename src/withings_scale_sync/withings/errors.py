"""Withings errors and the mapping from API responses to them.

Withings answers HTTP 200 with a JSON envelope ``{"status": <int>, "body": {...}}`` where
status 0 is success. The status families below are from the "Response Status" section of the
official API reference (https://developer.withings.com/api-reference/).
"""

from typing import Any

import httpx

AUTH_FAILED_STATUSES = frozenset({100, 101, 102, 200, 401})
UNAUTHORIZED_STATUSES = frozenset({214, 277, 2553, 2555})
# 522 is "Timeout" and 601 is "Too many request"; both are worth retrying.
TRANSIENT_STATUSES = frozenset({522, 601})


class WithingsError(Exception):
    """Base class for everything raised by the Withings code."""


class WithingsAuthError(WithingsError):
    """Withings must be re-authorized with ``withings-scale-sync auth withings`` (exit code 20)."""


class TokenPersistError(WithingsAuthError):
    """Withings issued new tokens but they could not be saved."""


class WithingsApiError(WithingsError):
    """Withings answered with an error that re-authorizing would not fix."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class WithingsUnavailableError(WithingsApiError):
    """A transient failure: network error, HTTP 5xx, timeout or rate limit (exit code 30)."""


class WithingsDataError(WithingsError):
    """Withings returned data in a shape this code does not understand."""


def parse_envelope(response: httpx.Response) -> dict[str, Any]:
    """Return the ``body`` of a successful response, or raise the matching error."""
    http_status = response.status_code
    if http_status in (401, 403):
        raise WithingsAuthError(f"Withings rejected the credentials (HTTP {http_status})")
    if http_status >= 500 or http_status == 429:
        raise WithingsUnavailableError(f"Withings returned HTTP {http_status}", http_status)
    if http_status != 200:
        raise WithingsApiError(f"Withings returned HTTP {http_status}", http_status)

    try:
        payload = response.json()
    except ValueError as exc:
        raise WithingsApiError("Withings returned a response that is not JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), int):
        raise WithingsApiError("Withings returned a response without a status")

    status: int = payload["status"]
    if status == 0:
        body = payload.get("body")
        if not isinstance(body, dict):
            raise WithingsApiError("Withings returned a successful response without a body")
        return body

    detail = payload.get("error")
    message = f"Withings returned status {status}" + (f": {detail}" if detail else "")
    if status in AUTH_FAILED_STATUSES or status in UNAUTHORIZED_STATUSES:
        raise WithingsAuthError(message)
    if status in TRANSIENT_STATUSES:
        raise WithingsUnavailableError(message, status)
    raise WithingsApiError(message, status)
