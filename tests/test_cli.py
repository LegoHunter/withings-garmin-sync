import json
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path

import httpx
import pytest
import respx
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from typer.testing import CliRunner

from scale_sync import __version__
from scale_sync.cli import app
from scale_sync.locking import exclusive_lock
from scale_sync.withings.auth import TOKEN_URL

from .garmin_stub import StubGarmin
from .helpers import fixture, form

runner = CliRunner()


def test_version_matches_package_metadata() -> None:
    assert __version__ == version("scale-sync")


def test_version_flag_prints_version_and_exits_zero() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"scale-sync {__version__}"


def test_no_arguments_shows_help() -> None:
    result = runner.invoke(app, [])

    assert "Usage" in result.output
    assert "--version" in result.output


# --- auth withings --------------------------------------------------------------------------

REDIRECT = "http://localhost:8765/callback"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", "client-secret-value")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_FORMAT", "text")
    monkeypatch.setattr("scale_sync.cli.new_state", lambda: "state-1")
    return tmp_path


def test_auth_withings_saves_tokens(configured: Path, respx_mock: respx.MockRouter) -> None:
    route = respx_mock.post(TOKEN_URL).respond(json=fixture("token_response.json"))

    result = runner.invoke(
        app, ["auth", "withings"], input=f"{REDIRECT}?code=the-code&state=state-1\n"
    )

    assert result.exit_code == 0, result.output
    assert "https://account.withings.com/oauth2_user/authorize2?" in result.output
    assert "state=state-1" in result.output
    assert "Withings is authorized" in result.output
    assert form(route.calls.last.request)["code"] == "the-code"
    saved = json.loads((configured / "withings" / "tokens.json").read_text())
    assert saved["refresh_token"] == "fixture-refresh-token-0001"
    for secret in (
        "fixture-refresh-token-0001",
        "fixture-access-token-0001",
        "client-secret-value",
    ):
        assert secret not in result.output


def test_auth_withings_rejects_a_mismatched_state(
    configured: Path, respx_mock: respx.MockRouter
) -> None:
    result = runner.invoke(
        app, ["auth", "withings"], input=f"{REDIRECT}?code=the-code&state=forged\n"
    )

    assert result.exit_code == 20
    assert "state" in result.output
    assert not respx_mock.calls
    assert not (configured / "withings" / "tokens.json").exists()


def test_auth_withings_expired_code_exits_20_with_a_hint(
    configured: Path, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(TOKEN_URL).respond(json={"status": 503, "body": {}, "error": "invalid code"})

    result = runner.invoke(app, ["auth", "withings"], input="stale-code\n")

    assert result.exit_code == 20
    assert "30 seconds" in result.output


def test_auth_withings_network_failure_exits_30(
    configured: Path, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(TOKEN_URL).mock(side_effect=httpx.ConnectError("no route"))

    result = runner.invoke(app, ["auth", "withings"], input="the-code\n")

    assert result.exit_code == 30


def test_auth_withings_refuses_to_run_while_the_data_directory_is_locked(configured: Path) -> None:
    with exclusive_lock(configured / ".lock"):
        result = runner.invoke(app, ["auth", "withings"], input="the-code\n")

    assert result.exit_code == 1
    assert "Suspend the CronJob" in result.output


def test_invalid_configuration_exits_2_and_names_the_variable() -> None:
    result = runner.invoke(app, ["auth", "withings"])

    assert result.exit_code == 2
    assert "WITHINGS_CLIENT_ID" in result.output


# --- auth garmin ----------------------------------------------------------------------------


@pytest.fixture
def garmin(configured: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    StubGarmin.reset()
    monkeypatch.setattr("scale_sync.garmin.garminconnect_adapter.Garmin", StubGarmin)
    monkeypatch.setattr("scale_sync.cli.getpass.getpass", lambda prompt="": "hunter2-password")
    yield configured / "garmin"
    StubGarmin.reset()


def test_auth_garmin_signs_in_with_mfa_and_saves_the_session(garmin: Path) -> None:
    StubGarmin.needs_mfa = True

    result = runner.invoke(app, ["auth", "garmin"], input="me@example.com\n123456\n")

    assert result.exit_code == 0, result.output
    assert "Garmin is signed in" in result.output
    assert StubGarmin.instances[-1].mfa_code == "123456"
    assert "fresh-for-me@example.com" in (garmin / "garmin_tokens.json").read_text()
    assert "hunter2-password" not in result.output
    assert "hunter2-password" not in (garmin / "garmin_tokens.json").read_text()


def test_auth_garmin_offers_to_grant_upload_consent(garmin: Path) -> None:
    StubGarmin.consent = False

    declined = runner.invoke(app, ["auth", "garmin"], input="me@example.com\nn\n")
    assert declined.exit_code == 0, declined.output
    assert "upload consent" in declined.output
    assert "Not granted" in declined.output
    assert StubGarmin.consent is False

    granted = runner.invoke(app, ["auth", "garmin"], input="me@example.com\ny\n")
    assert granted.exit_code == 0, granted.output
    assert "Upload consent granted" in granted.output
    assert StubGarmin.consent is True


def test_auth_garmin_wrong_password_exits_21(garmin: Path) -> None:
    StubGarmin.credential_error = GarminConnectAuthenticationError("401 Unauthorized")

    result = runner.invoke(app, ["auth", "garmin"], input="me@example.com\n")

    assert result.exit_code == 21
    assert "Garmin sign-in failed" in result.output
    assert not (garmin / "garmin_tokens.json").exists()


def test_auth_garmin_when_garmin_is_down_exits_31(garmin: Path) -> None:
    StubGarmin.credential_error = GarminConnectTooManyRequestsError("Too many login attempts")

    result = runner.invoke(app, ["auth", "garmin"], input="me@example.com\n")

    assert result.exit_code == 31


def test_auth_garmin_refuses_to_run_while_the_data_directory_is_locked(garmin: Path) -> None:
    with exclusive_lock(garmin.parent / ".lock"):
        result = runner.invoke(app, ["auth", "garmin"], input="me@example.com\n")

    assert result.exit_code == 1
    assert "Suspend the CronJob" in result.output
    assert StubGarmin.instances == []
