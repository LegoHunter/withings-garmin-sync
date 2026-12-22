"""Atomic JSON token store (DESIGN.md §5.6).

Withings refresh tokens rotate on every refresh, so a half-written or lost token file means a
manual re-authorization. Every write here either fully replaces the file or leaves it untouched.
"""

import contextlib
import json
import os
import secrets
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

FILE_MODE = 0o600
DIR_MODE = 0o700


class TokenStoreError(Exception):
    """The token file exists but cannot be used. Never recovered from automatically."""


def _fsync_directory(directory: Path) -> None:
    if sys.platform == "win32":  # pragma: no cover - directories cannot be opened on Windows
        return
    fd = os.open(directory, os.O_RDONLY)  # pragma: no cover - POSIX only
    try:  # pragma: no cover - POSIX only
        os.fsync(fd)
    finally:  # pragma: no cover - POSIX only
        os.close(fd)


def write_atomic(path: Path, data: bytes) -> None:
    """Write ``data`` to ``path`` so that a crash leaves either the old or the new content.

    Writes a temp file in the same directory, fsyncs it, renames it over the target, then
    fsyncs the directory. The file is created with mode 0600 and a new parent with mode 0700.
    """
    path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    _fsync_directory(path.parent)


class JsonTokenStore:
    """One JSON document on disk, with the previous version kept alongside as ``<name>.prev``.

    The ``.prev`` copy is for forensic debugging only and is never loaded by this class.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.previous_path = path.with_name(path.name + ".prev")

    def exists(self) -> bool:
        return self.path.exists()

    def load(self) -> dict[str, Any] | None:
        """Return the stored document, or ``None`` if nothing has been saved yet."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return None
        try:
            document = json.loads(raw)
        except ValueError as exc:
            raise TokenStoreError(f"{self.path} is not valid JSON") from exc
        if not isinstance(document, dict):
            raise TokenStoreError(f"{self.path} does not contain a JSON object")
        return document

    def save(self, document: dict[str, Any]) -> None:
        data = json.dumps(document, indent=2, sort_keys=True).encode()
        try:
            current = self.path.read_bytes()
        except FileNotFoundError:
            current = None
        if current is not None:
            write_atomic(self.previous_path, current)
        write_atomic(self.path, data)


@dataclass(frozen=True, slots=True)
class WithingsTokens:
    access_token: str
    refresh_token: str
    expires_at: datetime
    userid: str | None = None
    scope: str | None = None

    def __post_init__(self) -> None:
        if self.expires_at.tzinfo is None:
            raise ValueError("expires_at must be timezone-aware")

    def expires_within(self, now: datetime, margin: timedelta) -> bool:
        """True if the access token is expired or will expire within ``margin``."""
        return self.expires_at - now <= margin

    def to_document(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at.astimezone(UTC).isoformat(timespec="seconds"),
            "userid": self.userid,
            "scope": self.scope,
        }

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> "WithingsTokens":
        try:
            access_token = document["access_token"]
            refresh_token = document["refresh_token"]
            expires_at = datetime.fromisoformat(document["expires_at"])
        except (KeyError, TypeError, ValueError) as exc:
            # Name the problem, never the content: the document holds live tokens.
            raise TokenStoreError(
                f"token document is missing or has a malformed field ({type(exc).__name__})"
            ) from None
        if not (isinstance(access_token, str) and access_token):
            raise TokenStoreError("token document has no access_token")
        if not (isinstance(refresh_token, str) and refresh_token):
            raise TokenStoreError("token document has no refresh_token")
        if expires_at.tzinfo is None:
            raise TokenStoreError("token document expires_at has no time zone")
        userid = document.get("userid")
        scope = document.get("scope")
        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            userid=None if userid is None else str(userid),
            scope=None if scope is None else str(scope),
        )

    def __repr__(self) -> str:
        return f"WithingsTokens(expires_at={self.expires_at.isoformat()}, userid={self.userid!r})"


class WithingsTokenStore:
    def __init__(self, path: Path) -> None:
        self._store = JsonTokenStore(path)

    @property
    def path(self) -> Path:
        return self._store.path

    def load(self) -> WithingsTokens | None:
        document = self._store.load()
        return None if document is None else WithingsTokens.from_document(document)

    def save(self, tokens: WithingsTokens) -> None:
        self._store.save(tokens.to_document())
