"""Withings Measure API: ``getmeas`` with pagination and retries."""

import logging
import time
from collections.abc import Callable
from typing import Any

import httpx
from tenacity import (
    RetryCallState,
    Retrying,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from withings_scale_sync.withings.errors import (
    WithingsDataError,
    WithingsUnavailableError,
    parse_envelope,
)
from withings_scale_sync.withings.mapping import REQUESTED_MEASURE_TYPES

MEASURE_URL = "https://wbsapi.withings.net/measure"
CATEGORY_REAL_MEASURES = 1
MAX_ATTEMPTS = 3
MAX_PAGES = 500

log = logging.getLogger(__name__)


def new_http_client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0))


class WithingsClient:
    def __init__(
        self,
        http: httpx.Client,
        access_token: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._http = http
        self._access_token = access_token
        self._sleep = sleep

    def __repr__(self) -> str:
        return "WithingsClient()"

    @staticmethod
    def _log_retry(state: RetryCallState) -> None:
        error = state.outcome.exception() if state.outcome else None
        log.warning(
            "withings.fetch.retry",
            extra={"attempt": state.attempt_number, "error_class": type(error).__name__},
        )

    def _post(self, data: dict[str, str]) -> dict[str, Any]:
        retrying = Retrying(
            stop=stop_after_attempt(MAX_ATTEMPTS),
            wait=wait_exponential(multiplier=1, max=10),
            retry=retry_if_exception_type((httpx.TransportError, WithingsUnavailableError)),
            before_sleep=self._log_retry,
            sleep=self._sleep,
            reraise=True,
        )
        try:
            for attempt in retrying:
                with attempt:
                    response = self._http.post(
                        MEASURE_URL,
                        data=data,
                        headers={"Authorization": f"Bearer {self._access_token}"},
                    )
                    return parse_envelope(response)
        except httpx.TransportError as exc:
            raise WithingsUnavailableError(
                f"Could not reach Withings after {MAX_ATTEMPTS} attempts ({type(exc).__name__})"
            ) from exc
        raise AssertionError("unreachable")  # pragma: no cover

    def get_measure_groups(
        self,
        *,
        lastupdate: int | None = None,
        startdate: int | None = None,
        enddate: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch raw measure groups, following pagination.

        Pass ``lastupdate`` (groups created or modified after that epoch; used for routine
        sync) or both ``startdate`` and ``enddate`` (groups measured in that window; used for
        backfill). Withings documents these as alternatives, so they cannot be combined.
        """
        if (lastupdate is None) == (startdate is None and enddate is None):
            raise ValueError("pass either lastupdate, or startdate and enddate")
        if lastupdate is None and (startdate is None or enddate is None):
            raise ValueError("startdate and enddate must be given together")

        data = {
            "action": "getmeas",
            "category": str(CATEGORY_REAL_MEASURES),
            "meastypes": ",".join(str(code) for code in REQUESTED_MEASURE_TYPES),
        }
        if lastupdate is not None:
            data["lastupdate"] = str(lastupdate)
        else:
            data["startdate"] = str(startdate)
            data["enddate"] = str(enddate)

        groups: list[dict[str, Any]] = []
        seen_offsets: set[int] = set()
        for _ in range(MAX_PAGES):
            body = self._post(data)
            page = body.get("measuregrps")
            if not isinstance(page, list):
                raise WithingsDataError("getmeas response has no measuregrps list")
            groups.extend(page)
            if not body.get("more"):
                return groups
            offset = body.get("offset")
            if not isinstance(offset, int) or offset in seen_offsets:
                raise WithingsDataError("getmeas pagination did not advance")
            seen_offsets.add(offset)
            data["offset"] = str(offset)
        raise WithingsDataError(f"getmeas returned more than {MAX_PAGES} pages")
