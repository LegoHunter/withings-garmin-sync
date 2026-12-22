"""A stand-in for ``garminconnect.Garmin`` so adapter tests never touch the network."""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

from garminconnect import GarminConnectAuthenticationError, GarminConnectConnectionError

TOKEN_FILE = "garmin_tokens.json"


def jwt(exp: int) -> str:
    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")

    return f"{part({'alg': 'RS256'})}.{part({'exp': exp})}.signature"


def http_error(status: int, message: str = "API Error") -> GarminConnectConnectionError:
    error = GarminConnectConnectionError(f"{message} {status}")
    error.response = SimpleNamespace(status_code=status)
    return error


def write_tokens(token_dir: Path, marker: str = "stored", exp: int = 1_800_000_000) -> None:
    token_dir.mkdir(parents=True, exist_ok=True)
    (token_dir / TOKEN_FILE).write_text(
        json.dumps({"di_token": jwt(exp), "di_refresh_token": marker, "di_client_id": "c"})
    )


class StubGarmin:
    """Mimics the parts of ``Garmin`` the adapter uses, as read from garminconnect 0.3.22."""

    instances: ClassVar[list["StubGarmin"]] = []
    #: Raised by ``login`` when credentials are used.
    credential_error: ClassVar[Exception | None] = None
    #: Raised by ``login`` when stored tokens are used.
    token_error: ClassVar[Exception | None] = None
    needs_mfa: ClassVar[bool] = False
    save_after_login: ClassVar[bool] = True
    consent: ClassVar[bool] = True

    @classmethod
    def reset(cls) -> None:
        cls.instances = []
        cls.credential_error = None
        cls.token_error = None
        cls.needs_mfa = False
        cls.save_after_login = True
        cls.consent = True

    def __init__(
        self, email: str | None = None, password: str | None = None, prompt_mfa: Any = None
    ) -> None:
        self.email, self.password, self.prompt_mfa = email, password, prompt_mfa
        self.mfa_code: str | None = None
        self.logged_in_with: str | None = None
        self.uploads: list[tuple[str | None, dict[str, Any]]] = []
        self.upload_results: list[Any] = []
        self.weigh_ins: dict[str, Any] = {}
        self.days_requested: list[str] = []
        self.client = SimpleNamespace(dump=self._dump)
        StubGarmin.instances.append(self)

    def _dump(self, path: str) -> None:
        write_tokens(Path(path), marker=f"fresh-for-{self.email}")

    def login(self, tokenstore: str | None = None) -> tuple[None, None]:
        token_file = Path(tokenstore) / TOKEN_FILE if tokenstore else None
        if token_file is not None and token_file.exists():
            if StubGarmin.token_error is not None:
                raise StubGarmin.token_error
            self.logged_in_with = "tokens"
            return None, None
        if not self.email or not self.password:
            raise GarminConnectAuthenticationError("Username and password are required")
        if StubGarmin.credential_error is not None:
            raise StubGarmin.credential_error
        if StubGarmin.needs_mfa:
            if self.prompt_mfa is None:
                raise GarminConnectAuthenticationError("MFA required but no prompt_mfa")
            self.mfa_code = self.prompt_mfa()
        self.logged_in_with = "credentials"
        if tokenstore and StubGarmin.save_after_login:
            self._dump(tokenstore)
        return None, None

    def add_body_composition(self, timestamp: str | None, **fields: Any) -> Any:
        self.uploads.append((timestamp, fields))
        result = self.upload_results.pop(0) if self.upload_results else {}
        if isinstance(result, Exception):
            raise result
        return result

    def get_daily_weigh_ins(self, cdate: str) -> Any:
        self.days_requested.append(cdate)
        result = self.weigh_ins.get(cdate, {"dateWeightList": []})
        if isinstance(result, Exception):
            raise result
        return result

    def has_upload_consent(self) -> bool:
        return StubGarmin.consent

    def grant_upload_consent(self) -> dict[str, str]:
        StubGarmin.consent = True
        return {"consentState": "GRANTED"}
