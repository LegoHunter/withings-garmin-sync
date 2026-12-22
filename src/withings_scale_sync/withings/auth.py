"""Withings OAuth 2.0: authorize URL, code exchange, and refresh with token rotation.

Every refresh returns a new refresh token that replaces the old one (DESIGN.md §7.1), so the
new pair is written to disk before anything else happens.
"""

import hmac
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from withings_scale_sync.logging_setup import fingerprint
from withings_scale_sync.tokens import WithingsTokens, WithingsTokenStore
from withings_scale_sync.withings.errors import (
    TokenPersistError,
    WithingsApiError,
    WithingsAuthError,
    WithingsUnavailableError,
    parse_envelope,
)

AUTHORIZE_URL = "https://account.withings.com/oauth2_user/authorize2"
TOKEN_URL = "https://wbsapi.withings.net/v2/oauth2"  # noqa: S105
SCOPE = "user.metrics"
REFRESH_MARGIN = timedelta(minutes=5)

REAUTH_HINT = "Run `withings-scale-sync auth withings`."
CODE_EXPIRY_HINT = (
    "Authorization codes are valid for only 30 seconds. Run the command again and paste the "
    "redirect URL as soon as the browser shows it."
)

log = logging.getLogger(__name__)


def new_state() -> str:
    return secrets.token_urlsafe(24)


def authorize_url(client_id: str, redirect_uri: str, state: str) -> str:
    query = urlencode(
        {
            "response_type": "code",
            "client_id": client_id,
            "scope": SCOPE,
            "redirect_uri": redirect_uri,
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def parse_redirect(pasted: str, expected_state: str) -> str:
    """Extract the authorization code from what the operator pasted.

    Accepts the full redirect URL (the ``state`` is then validated) or the bare code.
    """
    text = pasted.strip()
    if not text:
        raise WithingsAuthError("Nothing was pasted.")
    if "://" not in text and "code=" not in text:
        if any(character.isspace() for character in text):
            raise WithingsAuthError("That does not look like a redirect URL or a code.")
        return text

    query = parse_qs(urlsplit(text).query if "://" in text else text.lstrip("?"))
    if "error" in query:
        raise WithingsAuthError(f"Withings did not grant access: {query['error'][0]}")
    state = query.get("state", [""])[0]
    if not hmac.compare_digest(state.encode(), expected_state.encode()):
        raise WithingsAuthError(
            "The state in the pasted URL does not match this sign-in attempt. "
            "Use the URL from the authorization link printed by this command."
        )
    code = query.get("code", [""])[0]
    if not code:
        raise WithingsAuthError("The pasted URL has no `code` parameter.")
    return code


def _tokens_from_body(body: dict[str, Any], now: datetime) -> WithingsTokens:
    access_token = body.get("access_token")
    refresh_token = body.get("refresh_token")
    expires_in = body.get("expires_in")
    if (
        not (isinstance(access_token, str) and access_token)
        or not (isinstance(refresh_token, str) and refresh_token)
        or not (isinstance(expires_in, int) and expires_in > 0)
    ):
        raise WithingsApiError("Withings token response is missing a required field")
    userid = body.get("userid")
    scope = body.get("scope")
    return WithingsTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=now + timedelta(seconds=expires_in),
        userid=None if userid is None else str(userid),
        scope=None if scope is None else str(scope),
    )


class WithingsAuth:
    def __init__(
        self,
        http: httpx.Client,
        *,
        client_id: str,
        client_secret: str,
        redirect_uri: str,
        store: WithingsTokenStore,
    ) -> None:
        self._http = http
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._store = store

    def authorize_url(self, state: str) -> str:
        return authorize_url(self._client_id, self._redirect_uri, state)

    def _request_token(self, grant: dict[str, str], *, attempts: int) -> dict[str, Any]:
        data = {
            "action": "requesttoken",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            **grant,
        }
        for attempt in range(1, attempts + 1):
            try:
                response = self._http.post(TOKEN_URL, data=data)
            except httpx.TransportError as exc:
                # No response arrived, so the server-side state is unknown but the old
                # refresh token is still usable: retrying is safe.
                if attempt < attempts:
                    log.warning(
                        "withings.token.retry",
                        extra={"error_class": type(exc).__name__, "attempt": attempt},
                    )
                    continue
                raise WithingsUnavailableError(
                    f"Could not reach Withings ({type(exc).__name__})"
                ) from exc
            # A response arrived. Never retry from here: the refresh token may be spent.
            return parse_envelope(response)
        raise AssertionError("unreachable")  # pragma: no cover

    def _save(self, tokens: WithingsTokens) -> None:
        try:
            self._store.save(tokens)
        except Exception as exc:
            log.error(
                "withings.token.save_failed",
                extra={
                    "error_class": type(exc).__name__,
                    "access_token_fingerprint": fingerprint(tokens.access_token),
                    "refresh_token_fingerprint": fingerprint(tokens.refresh_token),
                    "token_expires_at": tokens.expires_at.isoformat(),
                },
            )
            raise TokenPersistError(
                f"Withings issued new tokens but they could not be saved to {self._store.path} "
                f"({type(exc).__name__}). {REAUTH_HINT}"
            ) from exc

    def exchange_code(self, code: str, now: datetime) -> WithingsTokens:
        """Trade an authorization code for tokens and save them."""
        try:
            body = self._request_token(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": self._redirect_uri,
                },
                attempts=1,
            )
        except WithingsUnavailableError:
            raise
        except WithingsApiError as exc:
            raise WithingsAuthError(f"{exc}. {CODE_EXPIRY_HINT}") from exc
        tokens = _tokens_from_body(body, now)
        self._save(tokens)
        log.info(
            "withings.token.issued",
            extra={
                "token_expires_at": tokens.expires_at.isoformat(),
                "refresh_token_fingerprint": fingerprint(tokens.refresh_token),
            },
        )
        return tokens

    def refresh(self, tokens: WithingsTokens, now: datetime) -> WithingsTokens:
        """Refresh once and save the rotated tokens before returning."""
        try:
            body = self._request_token(
                {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token},
                attempts=2,
            )
        except WithingsUnavailableError:
            raise
        except WithingsAuthError as exc:
            raise WithingsAuthError(f"{exc}. {REAUTH_HINT}") from exc
        except WithingsApiError as exc:
            # Withings reports a spent or unknown refresh token as an "invalid params" status.
            raise WithingsAuthError(
                f"Withings rejected the refresh token ({exc}). {REAUTH_HINT}"
            ) from exc
        new_tokens = _tokens_from_body(body, now)
        self._save(new_tokens)
        log.info(
            "withings.token.refreshed",
            extra={
                "token_expires_at": new_tokens.expires_at.isoformat(),
                "refresh_token_fingerprint": fingerprint(new_tokens.refresh_token),
            },
        )
        return new_tokens

    def ensure_fresh(self, now: datetime) -> WithingsTokens:
        """Return usable tokens, refreshing if the access token expires within 5 minutes."""
        tokens = self._store.load()
        if tokens is None:
            raise WithingsAuthError(f"Withings has not been authorized yet. {REAUTH_HINT}")
        if tokens.expires_within(now, REFRESH_MARGIN):
            return self.refresh(tokens, now)
        return tokens
