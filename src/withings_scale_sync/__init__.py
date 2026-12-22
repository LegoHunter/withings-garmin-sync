"""Sync Withings scale weigh-ins to Garmin Connect."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("withings-scale-sync")
except PackageNotFoundError:  # pragma: no cover - running from an uninstalled checkout
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
