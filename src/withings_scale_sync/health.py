"""Optional health-check ping after each run (DESIGN.md §12.2).

On success the URL itself is requested; on failure ``<URL>/fail`` is, with the exit code in the
body. This is the healthchecks.io convention. The URL is a secret (anyone who has it can send
pings), so neither it nor an exception message that could contain it is ever logged.
"""

import logging

import httpx

ATTEMPTS = 2
TIMEOUT_SECONDS = 10.0

log = logging.getLogger(__name__)


def ping(url: str, exit_code: int, *, http: httpx.Client | None = None) -> bool:
    """Report a finished run. Never raises: a failed ping must not change the run's outcome."""
    client = http or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                if exit_code == 0:
                    response = client.get(url)
                else:
                    response = client.post(
                        f"{url.rstrip('/')}/fail",
                        content=f"withings-scale-sync exit code {exit_code}",
                    )
            except httpx.HTTPError as exc:
                problem: dict[str, object] = {"error_class": type(exc).__name__}
            else:
                if response.is_success:
                    log.info("healthcheck.ping.ok", extra={"reported_exit_code": exit_code})
                    return True
                problem = {"http_status": response.status_code}
            log.warning("healthcheck.ping.failed", extra={**problem, "attempt": attempt})
        return False
    finally:
        if http is None:
            client.close()
