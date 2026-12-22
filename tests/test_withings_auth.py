import io
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import respx

from withings_scale_sync.logging_setup import configure_logging, fingerprint
from withings_scale_sync.tokens import WithingsTokens, WithingsTokenStore
from withings_scale_sync.withings.auth import (
    TOKEN_URL,
    WithingsAuth,
    authorize_url,
    new_state,
    parse_redirect,
)
from withings_scale_sync.withings.client import MEASURE_URL
from withings_scale_sync.withings.errors import (
    TokenPersistError,
    WithingsApiError,
    WithingsAuthError,
    WithingsUnavailableError,
)

from .helpers import fixture, form

NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
REDIRECT = "http://localhost:8765/callback"
OLD = WithingsTokens("old-access-token", "old-refresh-token", NOW + timedelta(minutes=2), "363")


def token_response(access: str = "new-access-token", refresh: str = "new-refresh-token") -> Any:
    payload = fixture("token_response.json")
    payload["body"] |= {"access_token": access, "refresh_token": refresh}
    return payload


@pytest.fixture
def store(tmp_path: Path) -> WithingsTokenStore:
    return WithingsTokenStore(tmp_path / "withings" / "tokens.json")


@pytest.fixture
def auth(store: WithingsTokenStore) -> Any:
    with httpx.Client() as http:
        yield WithingsAuth(
            http,
            client_id="client-id",
            client_secret="client-secret",
            redirect_uri=REDIRECT,
            store=store,
        )


# --- authorize URL and redirect parsing ---------------------------------------------------


def test_authorize_url() -> None:
    url = urlsplit(authorize_url("client-id", REDIRECT, "state-1"))

    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        "https://account.withings.com/oauth2_user/authorize2"
    )
    assert {key: values[0] for key, values in parse_qs(url.query).items()} == {
        "response_type": "code",
        "client_id": "client-id",
        "scope": "user.metrics",
        "redirect_uri": REDIRECT,
        "state": "state-1",
    }


def test_states_are_random() -> None:
    assert new_state() != new_state()
    assert len(new_state()) >= 24


@pytest.mark.parametrize(
    "pasted",
    [
        f"{REDIRECT}?code=abc123&state=state-1",
        f"  {REDIRECT}?state=state-1&code=abc123\n",
        "?code=abc123&state=state-1",
        "code=abc123&state=state-1",
        "abc123",
    ],
)
def test_parse_redirect_accepts_url_or_bare_code(pasted: str) -> None:
    assert parse_redirect(pasted, "state-1") == "abc123"


@pytest.mark.parametrize(
    ("pasted", "message"),
    [
        (f"{REDIRECT}?code=abc123&state=someone-elses", "state"),
        (f"{REDIRECT}?code=abc123", "state"),
        (f"{REDIRECT}?state=state-1", "no `code`"),
        (f"{REDIRECT}?error=access_denied&state=state-1", "access_denied"),
        ("", "Nothing was pasted"),
        ("two words", "does not look like"),
    ],
)
def test_parse_redirect_rejects_bad_input(pasted: str, message: str) -> None:
    with pytest.raises(WithingsAuthError, match=message):
        parse_redirect(pasted, "state-1")


# --- code exchange ------------------------------------------------------------------------


def test_exchange_code_sends_documented_parameters_and_saves_tokens(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(TOKEN_URL).respond(json=token_response())

    tokens = auth.exchange_code("the-code", NOW)

    assert form(route.calls.last.request) == {
        "action": "requesttoken",
        "grant_type": "authorization_code",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "code": "the-code",
        "redirect_uri": REDIRECT,
    }
    assert tokens == WithingsTokens(
        "new-access-token",
        "new-refresh-token",
        NOW + timedelta(seconds=10800),
        userid="363",
        scope="user.metrics",
    )
    assert store.load() == tokens


def test_exchange_with_expired_code_says_to_try_again(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(TOKEN_URL).respond(json={"status": 503, "body": {}, "error": "invalid code"})

    with pytest.raises(WithingsAuthError, match="30 seconds") as excinfo:
        auth.exchange_code("stale-code", NOW)

    assert "invalid code" in str(excinfo.value)
    assert store.load() is None


def test_exchange_is_not_retried_on_network_error(
    auth: WithingsAuth, respx_mock: respx.MockRouter
) -> None:
    route = respx_mock.post(TOKEN_URL).mock(side_effect=httpx.ConnectError("no route"))

    with pytest.raises(WithingsUnavailableError):
        auth.exchange_code("the-code", NOW)

    assert route.call_count == 1


# --- refresh ------------------------------------------------------------------------------


def test_fresh_token_is_used_without_calling_withings(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    fresh = WithingsTokens("a", "r", NOW + timedelta(minutes=6))
    store.save(fresh)

    assert auth.ensure_fresh(NOW) == fresh
    assert not respx_mock.calls


@pytest.mark.parametrize("remaining", [timedelta(minutes=5), timedelta(0), timedelta(days=-30)])
def test_token_expiring_within_five_minutes_is_refreshed(
    auth: WithingsAuth,
    store: WithingsTokenStore,
    respx_mock: respx.MockRouter,
    remaining: timedelta,
) -> None:
    store.save(WithingsTokens("old-access-token", "old-refresh-token", NOW + remaining))
    route = respx_mock.post(TOKEN_URL).respond(json=token_response())

    tokens = auth.ensure_fresh(NOW)

    assert form(route.calls.last.request) == {
        "action": "requesttoken",
        "grant_type": "refresh_token",
        "client_id": "client-id",
        "client_secret": "client-secret",
        "refresh_token": "old-refresh-token",
    }
    assert tokens.access_token == "new-access-token"
    assert tokens.expires_at == NOW + timedelta(seconds=10800)


def test_refresh_persists_both_new_tokens_before_any_other_call(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    respx_mock.post(TOKEN_URL).respond(json=token_response())
    on_disk_at_next_call: list[WithingsTokens | None] = []

    def next_call(request: httpx.Request) -> httpx.Response:
        on_disk_at_next_call.append(store.load())
        return httpx.Response(200, json=fixture("getmeas_empty.json"))

    respx_mock.post(MEASURE_URL).mock(side_effect=next_call)

    tokens = auth.ensure_fresh(NOW)
    httpx.post(MEASURE_URL, headers={"Authorization": f"Bearer {tokens.access_token}"})

    (saved,) = on_disk_at_next_call
    assert saved is not None
    assert saved.access_token == "new-access-token"
    assert saved.refresh_token == "new-refresh-token"
    previous = store.path.with_name("tokens.json.prev").read_text()
    assert "old-refresh-token" in previous


def test_refresh_is_called_once_when_withings_responds(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    route = respx_mock.post(TOKEN_URL).respond(json=token_response())

    auth.ensure_fresh(NOW)

    assert route.call_count == 1


@pytest.mark.parametrize(
    "payload",
    [
        {"status": 401, "body": {}, "error": "invalid_token: The access token is invalid"},
        {"status": 100, "body": {}},
        {"status": 503, "body": {}, "error": "Invalid Params: invalid refresh_token"},
        {"status": 2555, "body": {}},
    ],
)
def test_rejected_refresh_token_requires_reauth_and_is_not_retried(
    auth: WithingsAuth,
    store: WithingsTokenStore,
    respx_mock: respx.MockRouter,
    payload: dict[str, Any],
) -> None:
    store.save(OLD)
    route = respx_mock.post(TOKEN_URL).respond(json=payload)

    with pytest.raises(WithingsAuthError, match="withings-scale-sync auth withings"):
        auth.ensure_fresh(NOW)

    assert route.call_count == 1
    assert store.load() == OLD


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(503, text="upstream unavailable"),
        httpx.Response(200, json={"status": 601, "body": {}, "error": "Too Many Request"}),
        httpx.Response(200, json={"status": 522, "body": {}}),
    ],
)
def test_no_retry_after_any_response_even_a_transient_one(
    auth: WithingsAuth,
    store: WithingsTokenStore,
    respx_mock: respx.MockRouter,
    response: httpx.Response,
) -> None:
    store.save(OLD)
    route = respx_mock.post(TOKEN_URL).mock(return_value=response)

    with pytest.raises(WithingsUnavailableError) as excinfo:
        auth.ensure_fresh(NOW)

    assert not isinstance(excinfo.value, WithingsAuthError)
    assert route.call_count == 1
    assert store.load() == OLD


def test_network_error_without_a_response_is_retried_once(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    route = respx_mock.post(TOKEN_URL).mock(
        side_effect=[httpx.ConnectError("no route"), httpx.Response(200, json=token_response())]
    )

    tokens = auth.ensure_fresh(NOW)

    assert route.call_count == 2
    assert tokens.refresh_token == "new-refresh-token"
    assert store.load() == tokens


def test_two_network_errors_give_up_and_keep_the_old_tokens(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    route = respx_mock.post(TOKEN_URL).mock(side_effect=httpx.ReadTimeout("timed out"))

    with pytest.raises(WithingsUnavailableError):
        auth.ensure_fresh(NOW)

    assert route.call_count == 2
    assert store.load() == OLD


def test_missing_tokens_require_auth(auth: WithingsAuth) -> None:
    with pytest.raises(WithingsAuthError, match="not been authorized"):
        auth.ensure_fresh(NOW)


def test_incomplete_token_response_is_an_api_error(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    respx_mock.post(TOKEN_URL).respond(json={"status": 0, "body": {"access_token": "only"}})

    with pytest.raises(WithingsApiError, match="missing a required field"):
        auth.ensure_fresh(NOW)

    assert store.load() == OLD


def test_failed_save_after_refresh_logs_fingerprints_never_tokens(
    auth: WithingsAuth,
    store: WithingsTokenStore,
    respx_mock: respx.MockRouter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store.save(OLD)
    respx_mock.post(TOKEN_URL).respond(json=token_response())
    stream = io.StringIO()
    configure_logging("INFO", "json", stream=stream)

    def disk_full(tokens: WithingsTokens) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(store, "save", disk_full)

    with pytest.raises(TokenPersistError, match="could not be saved") as excinfo:
        auth.ensure_fresh(NOW)

    output = stream.getvalue()
    assert "withings.token.save_failed" in output
    assert fingerprint("new-refresh-token") in output
    assert fingerprint("new-access-token") in output
    for secret in ("new-refresh-token", "new-access-token", "old-refresh-token", "client-secret"):
        assert secret not in output
        assert secret not in str(excinfo.value)


def test_successful_refresh_logs_expiry_and_fingerprint_only(
    auth: WithingsAuth, store: WithingsTokenStore, respx_mock: respx.MockRouter
) -> None:
    store.save(OLD)
    respx_mock.post(TOKEN_URL).respond(json=token_response())
    stream = io.StringIO()
    configure_logging("INFO", "json", stream=stream)

    auth.ensure_fresh(NOW)

    output = stream.getvalue()
    assert "withings.token.refreshed" in output
    assert fingerprint("new-refresh-token") in output
    assert (NOW + timedelta(seconds=10800)).isoformat() in output
    assert "new-refresh-token" not in output
    assert "new-access-token" not in output
