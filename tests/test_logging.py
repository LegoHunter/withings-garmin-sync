import hashlib
import io
import json
import logging
from typing import Any

import pytest

from withings_scale_sync.logging_setup import (
    REDACTED,
    add_secret_values,
    configure_logging,
    fingerprint,
    is_secret_field,
    new_run_id,
)

ACCESS_TOKEN = "at-9f8e7d6c5b4a"
REFRESH_TOKEN = "rt-1a2b3c4d5e6f"
CLIENT_SECRET = "cs-0123456789abcdef"

log = logging.getLogger("withings_scale_sync.test")


def capture(log_format: str = "json", **kwargs: Any) -> io.StringIO:
    stream = io.StringIO()
    configure_logging("DEBUG", log_format, stream=stream, **kwargs)
    return stream


def events(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_json_line_has_required_fields() -> None:
    stream = capture(run_id="run123")

    log.info("weighin.uploaded", extra={"grpid": 42, "weight_kg": 75.75})

    (event,) = events(stream)
    assert event["event"] == "weighin.uploaded"
    assert event["level"] == "INFO"
    assert event["run_id"] == "run123"
    assert event["grpid"] == 42
    assert event["weight_kg"] == 75.75
    assert event["ts"].endswith("+00:00")


def test_one_json_object_per_line() -> None:
    stream = capture()

    log.info("run.start")
    log.warning("run.stale", extra={"detail": "line one\nline two"})

    assert len(stream.getvalue().splitlines()) == 2
    assert [event["event"] for event in events(stream)] == ["run.start", "run.stale"]


def test_level_is_respected() -> None:
    stream = io.StringIO()
    configure_logging("WARNING", "json", stream=stream)

    log.info("quiet")
    log.warning("loud")

    assert [event["event"] for event in events(stream)] == ["loud"]


def test_text_format() -> None:
    stream = capture("text")

    log.info("weighin.skipped", extra={"grpid": 7, "reason": "implausible"})

    line = stream.getvalue().strip()
    assert "INFO" in line
    assert line.endswith("weighin.skipped grpid=7 reason=implausible")


@pytest.mark.parametrize(
    "name",
    [
        "access_token",
        "refresh_token",
        "refreshToken",
        "client_secret",
        "withings_client_secret",
        "password",
        "garmin_password",
        "mfa_code",
        "code",
        "Authorization",
        "api_key",
        "healthcheck_url",
        "tokens",
    ],
)
def test_secret_field_names(name: str) -> None:
    assert is_secret_field(name)


@pytest.mark.parametrize(
    "name",
    ["grpid", "weight_kg", "token_fingerprint", "token_expires_at", "exit_code", "status_code"],
)
def test_non_secret_field_names(name: str) -> None:
    assert not is_secret_field(name)


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_secret_fields_are_redacted(log_format: str) -> None:
    stream = capture(log_format)

    log.info(
        "withings.token.refreshed",
        extra={
            "access_token": ACCESS_TOKEN,
            "refresh_token": REFRESH_TOKEN,
            "client_secret": CLIENT_SECRET,
            "password": "hunter2-password",
            "mfa_code": "123456",
            "token_fingerprint": fingerprint(REFRESH_TOKEN),
        },
    )

    output = stream.getvalue()
    for secret in (ACCESS_TOKEN, REFRESH_TOKEN, CLIENT_SECRET, "hunter2-password", "123456"):
        assert secret not in output
    assert REDACTED in output
    assert fingerprint(REFRESH_TOKEN) in output


def test_nested_secret_fields_are_redacted() -> None:
    stream = capture()

    log.info(
        "withings.response",
        extra={
            "body": {
                "status": 0,
                "body": {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN},
                "attempts": [{"password": "hunter2-password"}],
            }
        },
    )

    (event,) = events(stream)
    assert event["body"]["status"] == 0
    assert event["body"]["body"] == {"access_token": REDACTED, "refresh_token": REDACTED}
    assert event["body"]["attempts"] == [{"password": REDACTED}]
    assert ACCESS_TOKEN not in stream.getvalue()


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_known_secret_values_are_scrubbed_wherever_they_appear(log_format: str) -> None:
    stream = capture(log_format, secret_values=[ACCESS_TOKEN, CLIENT_SECRET])

    log.error("request failed with Bearer %s", ACCESS_TOKEN)
    log.info("http.request", extra={"url": f"https://api.example/x?client_secret={CLIENT_SECRET}"})
    log.info("config", extra={"settings": {"detail": [f"value={CLIENT_SECRET}"]}})

    output = stream.getvalue()
    assert ACCESS_TOKEN not in output
    assert CLIENT_SECRET not in output
    assert output.count(REDACTED) == 3


@pytest.mark.parametrize("log_format", ["json", "text"])
def test_known_secret_values_are_scrubbed_from_tracebacks(log_format: str) -> None:
    stream = capture(log_format, secret_values=[REFRESH_TOKEN])

    try:
        raise RuntimeError(f"refresh failed for {REFRESH_TOKEN}")
    except RuntimeError:
        log.exception("run.crashed")

    output = stream.getvalue()
    assert "RuntimeError" in output
    assert REFRESH_TOKEN not in output


def test_short_registered_values_do_not_mangle_output() -> None:
    stream = capture(secret_values=["", "a"])

    log.info("run.start", extra={"detail": "a plain message"})

    assert events(stream)[0]["detail"] == "a plain message"


def test_non_serialisable_values_are_stringified() -> None:
    stream = capture()

    log.info("run.start", extra={"when": object.__new__(type("Thing", (), {"__str__": str}))})

    assert "when" in events(stream)[0]


def test_fingerprint_is_first_six_hex_chars_of_sha256() -> None:
    assert fingerprint(REFRESH_TOKEN) == hashlib.sha256(REFRESH_TOKEN.encode()).hexdigest()[:6]
    assert fingerprint(REFRESH_TOKEN) != fingerprint(ACCESS_TOKEN)


def test_run_ids_are_unique() -> None:
    assert new_run_id() != new_run_id()
    assert len(new_run_id()) == 12


def test_secrets_learned_later_are_scrubbed() -> None:
    stream = capture(secret_values=[CLIENT_SECRET])

    add_secret_values(["typed-password-value"])
    log.warning("login failed for typed-password-value and %s", CLIENT_SECRET)

    output = stream.getvalue()
    assert "typed-password-value" not in output
    assert CLIENT_SECRET not in output


def test_http_library_request_logging_is_quiet() -> None:
    stream = capture()

    logging.getLogger("httpx").info("HTTP Request: POST https://example.invalid/secret-path")
    logging.getLogger("httpx").warning("something worth knowing")

    assert [event["event"] for event in events(stream)] == ["something worth knowing"]
