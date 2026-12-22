import json
from collections.abc import Iterator
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from freezegun import freeze_time
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from typer.testing import CliRunner

from scale_sync import __version__, cli
from scale_sync.cli import app
from scale_sync.ledger import Ledger
from scale_sync.locking import exclusive_lock
from scale_sync.models import SyncStatus
from scale_sync.tokens import WithingsTokens, WithingsTokenStore
from scale_sync.withings.auth import TOKEN_URL
from scale_sync.withings.client import MEASURE_URL, WithingsClient

from .garmin_stub import StubGarmin, write_tokens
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


# --- run and backfill -----------------------------------------------------------------------

FROZEN = "2026-07-10 12:00:00"


@pytest.fixture
def ready(garmin: Path, respx_mock: respx.MockRouter) -> Path:
    """Both services signed in, and Withings holding the six fixture measure groups."""
    data_dir = garmin.parent
    WithingsTokenStore(data_dir / "withings" / "tokens.json").save(
        WithingsTokens(
            "stored-access-token", "stored-refresh-token", datetime(2026, 7, 10, 14, 0, tzinfo=UTC)
        )
    )
    write_tokens(garmin)
    respx_mock.post(MEASURE_URL).respond(json=fixture("getmeas_single_page.json"))
    return data_dir


@pytest.fixture
def intervals(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record the upload pace each command asks for, and run the uploads without waiting."""
    seen: list[float] = []
    real = cli._garmin_uploader

    def spy(settings: Any, **kwargs: Any) -> Any:
        seen.append(kwargs["min_interval"])
        return real(settings, **kwargs | {"min_interval": 0})

    monkeypatch.setattr(cli, "_garmin_uploader", spy)
    return seen


def log_events(output: str, name: str) -> list[dict[str, Any]]:
    events = []
    for line in output.splitlines():
        if line.startswith("{"):
            event = json.loads(line)
            if event["event"] == name:
                events.append(event)
    return events


@freeze_time(FROZEN)
@pytest.mark.usefixtures("intervals")
def test_run_uploads_new_weigh_ins_and_second_run_uploads_nothing(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_FORMAT", "json")
    monkeypatch.setenv("SYNC_START_DATE", "2026-06-22")

    first = runner.invoke(app, ["run"])

    assert first.exit_code == 0, first.output
    stub = StubGarmin.instances[-1]
    # Six groups: one has no weight, one is a 6.2 kg pet; four are uploaded, oldest first.
    assert [fields["weight"] for _, fields in stub.uploads] == [75.75, 75.5, 80.0, 75.4]
    assert stub.uploads[0][0] == "2026-07-01T07:30:00-04:00"
    (start,) = log_events(first.output, "run.start")
    assert start["version"] == __version__
    assert "client-secret-value" not in first.output
    (end,) = log_events(first.output, "run.end")
    assert (end["fetched"], end["uploaded"], end["failed"], end["exit_code"]) == (6, 4, 0, 0)
    assert (end["skipped_no_weight"], end["skipped_implausible"]) == (1, 1)
    assert all(line.startswith("{") for line in first.output.splitlines() if line.strip())

    second = runner.invoke(app, ["run"])

    assert second.exit_code == 0, second.output
    # Nothing to upload, so the second run never even opened a Garmin session.
    assert StubGarmin.instances == [stub]
    assert len(stub.uploads) == 4
    (end,) = log_events(second.output, "run.end")
    assert end["uploaded"] == 0


@freeze_time(FROZEN)
def test_run_dry_run_touches_neither_garmin_nor_the_ledger(ready: Path) -> None:
    result = runner.invoke(app, ["run", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert StubGarmin.instances == []
    assert result.output.count("weighin.would_upload") == 4
    assert "75.75kg (167.0lb)" in result.output
    assert "would upload 4" in result.output
    with Ledger(ready / "scale-sync.db") as ledger:
        assert ledger.counts_by_status() == dict.fromkeys(SyncStatus, 0)
        assert ledger.cursor is None
        assert ledger.last_run_at is None


@freeze_time(FROZEN)
def test_dry_run_still_saves_refreshed_withings_tokens(
    ready: Path, respx_mock: respx.MockRouter
) -> None:
    store = WithingsTokenStore(ready / "withings" / "tokens.json")
    store.save(
        WithingsTokens("old-access", "old-refresh", datetime(2026, 7, 10, 12, 1, tzinfo=UTC))
    )
    respx_mock.post(TOKEN_URL).respond(json=fixture("token_response.json"))

    result = runner.invoke(app, ["run", "--dry-run"])

    assert result.exit_code == 0, result.output
    saved = store.load()
    assert saved is not None
    assert saved.refresh_token == "fixture-refresh-token-0001"
    measure_call = respx_mock.calls.last.request
    assert measure_call.headers["Authorization"] == "Bearer fixture-access-token-0001"


@freeze_time(FROZEN)
def test_backfill_uses_the_date_window_and_the_slower_pace(
    ready: Path, respx_mock: respx.MockRouter, intervals: list[float]
) -> None:
    result = runner.invoke(app, ["backfill", "--since", "2026-06-22", "--until", "2026-07-05"])

    assert result.exit_code == 0, result.output
    assert intervals == [3.0]
    sent = form(respx_mock.calls.last.request)
    assert sent["startdate"] == str(int(datetime(2026, 6, 22, 4, 0, tzinfo=UTC).timestamp()))
    assert sent["enddate"] == str(int(datetime(2026, 7, 6, 4, 0, tzinfo=UTC).timestamp()) - 1)
    assert "lastupdate" not in sent
    assert len(StubGarmin.instances[-1].uploads) == 4


@freeze_time(FROZEN)
def test_run_uses_the_normal_pace(ready: Path, intervals: list[float]) -> None:
    assert runner.invoke(app, ["run"]).exit_code == 0
    assert intervals == [1.0]


@freeze_time(FROZEN)
def test_backfill_dry_run(ready: Path) -> None:
    result = runner.invoke(app, ["backfill", "--since", "2026-06-22", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "would upload 4" in result.output
    assert StubGarmin.instances == []


def test_backfill_rejects_a_reversed_window_and_a_bad_date(ready: Path) -> None:
    reversed_window = runner.invoke(
        app, ["backfill", "--since", "2026-07-05", "--until", "2026-06-22"]
    )
    bad_date = runner.invoke(app, ["backfill", "--since", "22/06/2026"])

    assert reversed_window.exit_code == 2
    assert "--until must not be earlier" in reversed_window.output
    assert bad_date.exit_code == 2
    assert StubGarmin.instances == []


@freeze_time(FROZEN)
def test_run_exits_0_when_another_run_holds_the_lock(ready: Path) -> None:
    with exclusive_lock(ready / ".lock"):
        result = runner.invoke(app, ["run"])

    assert result.exit_code == 0
    assert "run.locked" in result.output
    assert StubGarmin.instances == []


@freeze_time(FROZEN)
def test_run_without_withings_tokens_exits_20(ready: Path) -> None:
    (ready / "withings" / "tokens.json").unlink()

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 20
    assert "scale-sync auth withings" in result.output


@freeze_time(FROZEN)
def test_run_with_a_corrupt_withings_token_file_exits_20(ready: Path) -> None:
    (ready / "withings" / "tokens.json").write_text("{broken")

    assert runner.invoke(app, ["run"]).exit_code == 20


@freeze_time(FROZEN)
def test_run_with_a_revoked_withings_token_exits_20(
    ready: Path, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(MEASURE_URL).respond(json={"status": 401, "body": {}, "error": "invalid_token"})

    assert runner.invoke(app, ["run"]).exit_code == 20


@freeze_time(FROZEN)
def test_run_when_withings_is_down_exits_30(
    ready: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "WithingsClient", lambda http, token: WithingsClient(http, token, sleep=lambda s: None)
    )
    respx_mock.post(MEASURE_URL).respond(503)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 30
    assert "run.failed" in result.output


@freeze_time(FROZEN)
def test_run_with_an_invalid_garmin_session_exits_21(ready: Path) -> None:
    StubGarmin.token_error = GarminConnectAuthenticationError("DI token refresh failed: 401")

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 21
    assert "scale-sync auth garmin" in result.output
    with Ledger(ready / "scale-sync.db") as ledger:
        assert ledger.counts_by_status()[SyncStatus.SYNCED] == 0
        assert ledger.cursor is None


@freeze_time(FROZEN)
def test_unexpected_error_exits_1_and_is_logged(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(cli, "run_sync", boom)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 1
    assert "run.crashed" in result.output
    assert "RuntimeError" in result.output
