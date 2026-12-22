"""Structured logging with secret redaction (DESIGN.md §12.1).

Log an event as ``logger.info("weighin.uploaded", extra={"grpid": 1, ...})``. The message is
the event name; everything in ``extra`` becomes a field.
"""

import hashlib
import json
import logging
import re
import sys
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, TextIO

REDACTED = "[REDACTED]"

_SECRET_FIELD = re.compile(
    r"token|secret|password|passwd|mfa|authorization|api_?key|credential|cookie|healthcheck_url",
    re.IGNORECASE,
)
# "code" is the OAuth authorization code.
_SECRET_FIELD_EXACT = frozenset({"code"})
# Fields that describe a secret without revealing it.
_SAFE_SUFFIXES = ("_fingerprint", "_expires_at", "_expires_in", "_present")
# Shorter registered values are ignored: replacing them would mangle unrelated text.
_MIN_SECRET_LENGTH = 4

_RESERVED = frozenset(logging.makeLogRecord({}).__dict__) | {"message", "asctime", "taskName"}
_BASE_FIELDS = frozenset({"ts", "level", "event", "run_id", "exception"})


def fingerprint(secret: str) -> str:
    """A short, non-reversible identifier for a token: first 6 hex chars of its SHA-256."""
    return hashlib.sha256(secret.encode()).hexdigest()[:6]


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def is_secret_field(name: str) -> bool:
    lowered = name.lower()
    if lowered.endswith(_SAFE_SUFFIXES):
        return False
    return lowered in _SECRET_FIELD_EXACT or _SECRET_FIELD.search(lowered) is not None


class RedactionFilter(logging.Filter):
    """Redacts fields with secret-bearing names, and known secret values wherever they appear."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = sorted(
            {value for value in secret_values if len(value) >= _MIN_SECRET_LENGTH},
            key=len,
            reverse=True,
        )

    def add(self, secret_values: Iterable[str]) -> None:
        merged = {*self._secrets, *secret_values}
        self._secrets = sorted(
            (value for value in merged if len(value) >= _MIN_SECRET_LENGTH), key=len, reverse=True
        )

    def scrub(self, text: str) -> str:
        for secret in self._secrets:
            text = text.replace(secret, REDACTED)
        return text

    def _redact(self, key: str, value: Any) -> Any:
        if is_secret_field(key):
            return REDACTED
        if isinstance(value, dict):
            return {str(k): self._redact(str(k), v) for k, v in value.items()}
        if isinstance(value, list | tuple):
            return [self._redact(key, item) for item in value]
        if isinstance(value, str):
            return self.scrub(value)
        if value is None or isinstance(value, bool | int | float):
            return value
        return self.scrub(str(value))

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self.scrub(record.getMessage())
        record.args = None
        for key, value in list(record.__dict__.items()):
            if key not in _RESERVED:
                record.__dict__[key] = self._redact(key, value)
        if record.exc_info:
            record.exc_text = self.scrub(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = self.scrub(record.exc_text)
        return True


class _RunIdFilter(logging.Filter):
    def __init__(self, run_id: str | None) -> None:
        super().__init__()
        self._run_id = run_id

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = self._run_id
        return True


def _fields(record: logging.LogRecord) -> dict[str, Any]:
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _RESERVED and key not in _BASE_FIELDS
    }


def _timestamp(record: logging.LogRecord) -> str:
    return datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds")


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": _timestamp(record),
            "level": record.levelname,
            "event": record.getMessage(),
            "run_id": getattr(record, "run_id", None),
            **_fields(record),
        }
        exception = record.exc_text or (
            self.formatException(record.exc_info) if record.exc_info else None
        )
        if exception:
            payload["exception"] = exception
        return json.dumps(payload, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        parts = [_timestamp(record), f"{record.levelname:<7}", record.getMessage()]
        parts += [f"{key}={value}" for key, value in _fields(record).items()]
        line = " ".join(parts)
        exception = record.exc_text or (
            self.formatException(record.exc_info) if record.exc_info else None
        )
        return f"{line}\n{exception}" if exception else line


def configure_logging(
    level: str = "INFO",
    log_format: str = "json",
    *,
    run_id: str | None = None,
    secret_values: Iterable[str] = (),
    stream: TextIO | None = None,
) -> None:
    """Send all logging to one stream (stderr by default) through the redaction filter."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.addFilter(_RunIdFilter(run_id))
    handler.addFilter(RedactionFilter(secret_values))
    handler.setFormatter(JsonFormatter() if log_format == "json" else TextFormatter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # These log every request URL at INFO. Our own events say what matters.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, root.level))


def add_secret_values(secret_values: Iterable[str]) -> None:
    """Register secrets learned after start-up (for example a typed password) for scrubbing."""
    values = list(secret_values)
    for handler in logging.getLogger().handlers:
        for log_filter in handler.filters:
            if isinstance(log_filter, RedactionFilter):
                log_filter.add(values)
