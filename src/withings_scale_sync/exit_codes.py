"""Process exit codes (DESIGN.md §11)."""

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    UNEXPECTED_ERROR = 1
    INVALID_CONFIG = 2
    PARTIAL_FAILURE = 10
    WITHINGS_REAUTH_REQUIRED = 20
    GARMIN_REAUTH_REQUIRED = 21
    WITHINGS_UNAVAILABLE = 30
    GARMIN_UNAVAILABLE = 31
