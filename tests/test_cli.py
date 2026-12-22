import json
import re
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from freezegun import freeze_time
from garminconnect import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from typer.testing import CliRunner

from withings_scale_sync import __version__, cli
from withings_scale_sync.cli import app
from withings_scale_sync.ledger import Ledger
from withings_scale_sync.locking import exclusive_lock
from withings_scale_sync.models import SyncStatus, WeighIn
from withings_scale_sync.tokens import WithingsTokens, WithingsTokenStore
from withings_scale_sync.withings.auth import TOKEN_URL
from withings_scale_sync.withings.client import MEASURE_URL, WithingsClient

from .garmin_stub import StubGarmin, http_error, write_tokens
from .helpers import fixture, form

runner = CliRunner()


def test_version_matches_package_metadata() -> None:
    assert __version__ == version("withings-scale-sync")


def test_version_flag_prints_version_and_exits_zero() -> None:
    result = runner.invoke(app, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"withings-scale-sync {__version__}"


def test_no_arguments_shows_help() -> None:
    result = runner.invoke(app, [])

    # On GitHub Actions the help is styled, which puts escape codes inside the option names.
    plain = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert "Usage" in plain
    assert "--version" in plain


# --- auth withings --------------------------------------------------------------------------

REDIRECT = "http://localhost:8765/callback"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "client-id-value")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", "client-secret-value")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOG_FORMAT", "text")
    monkeypatch.setattr("withings_scale_sync.cli.new_state", lambda: "state-1")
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
    monkeypatch.setattr("withings_scale_sync.garmin.garminconnect_adapter.Garmin", StubGarmin)
    monkeypatch.setattr(
        "withings_scale_sync.cli.getpass.getpass", lambda prompt="": "hunter2-password"
    )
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
        seen.append(kwargs.get("min_interval", -1.0))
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
    with Ledger(ready / "withings-scale-sync.db") as ledger:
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
    assert "withings-scale-sync auth withings" in result.output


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
    assert "withings-scale-sync auth garmin" in result.output
    with Ledger(ready / "withings-scale-sync.db") as ledger:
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


# --- health-check pings ---------------------------------------------------------------------

PING_URL = "https://hc.example.test/ping/1b2c3d4e-secret-uuid"


@pytest.fixture
def pings(ready: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("HEALTHCHECK_URL", PING_URL)
    return SimpleNamespace(
        ok=respx_mock.get(PING_URL).respond(200),
        fail=respx_mock.post(PING_URL + "/fail").respond(200),
        data_dir=ready,
    )


@freeze_time(FROZEN)
@pytest.mark.usefixtures("intervals")
def test_successful_run_pings_the_healthcheck(pings: Any) -> None:
    result = runner.invoke(app, ["run"])

    assert result.exit_code == 0, result.output
    assert (pings.ok.call_count, pings.fail.call_count) == (1, 0)
    assert "healthcheck.ping.ok" in result.output
    assert "secret-uuid" not in result.output
    assert "healthcheck_enabled" in result.output


@freeze_time(FROZEN)
def test_failed_run_pings_the_fail_address_with_the_exit_code(pings: Any) -> None:
    (pings.data_dir / "withings" / "tokens.json").unlink()

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 20
    assert (pings.ok.call_count, pings.fail.call_count) == (0, 1)
    assert pings.fail.calls.last.request.content == b"withings-scale-sync exit code 20"


@freeze_time(FROZEN)
@pytest.mark.usefixtures("intervals")
def test_a_failing_ping_does_not_change_the_exit_code(
    pings: Any, respx_mock: respx.MockRouter
) -> None:
    respx_mock.get(PING_URL).respond(500)

    result = runner.invoke(app, ["run"])

    assert result.exit_code == 0, result.output
    assert "healthcheck.ping.failed" in result.output


@freeze_time(FROZEN)
@pytest.mark.usefixtures("intervals")
def test_dry_runs_backfills_and_locked_runs_do_not_ping(pings: Any) -> None:
    assert runner.invoke(app, ["run", "--dry-run"]).exit_code == 0
    assert runner.invoke(app, ["backfill", "--since", "2026-06-22"]).exit_code == 0
    with exclusive_lock(pings.data_dir / ".lock"):
        assert runner.invoke(app, ["run"]).exit_code == 0

    assert (pings.ok.call_count, pings.fail.call_count) == (0, 0)


# --- status ---------------------------------------------------------------------------------


def weigh_in(grpid: int, kg: float = 75.75) -> WeighIn:
    return WeighIn(grpid=grpid, measured_at=datetime(2026, 7, 1, 11, 30, tzinfo=UTC), weight_kg=kg)


@freeze_time(FROZEN)
def test_status_before_anything_has_been_set_up(configured: Path) -> None:
    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert "not created yet" in result.output
    assert (
        "Withings:        not authorized. Run `withings-scale-sync auth withings`." in result.output
    )
    assert "Garmin:          not signed in. Run `withings-scale-sync auth garmin`." in result.output
    assert not (configured / "withings-scale-sync.db").exists()


@freeze_time(FROZEN)
@pytest.mark.usefixtures("intervals")
def test_status_after_a_run(ready: Path) -> None:
    assert runner.invoke(app, ["run"]).exit_code == 0

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert f"withings-scale-sync {__version__}" in result.output
    assert "Last run:        2026-07-10 08:00 EDT (about a minute ago)" in result.output
    assert "Last success:    2026-07-10 08:00 EDT (about a minute ago)" in result.output
    assert "STALE" not in result.output
    # The newest fixture group was modified at 2026-07-06 11:30:20 UTC.
    assert "Fetch cursor:    2026-07-06 07:30 EDT (4 days ago)" in result.output
    assert "Weigh-ins:       4 synced, 1 skipped, 0 failed" in result.output
    assert "Failed weigh-ins" not in result.output
    assert "Access token valid until 2026-07-10 10:00 EDT (in 2 hours)" in result.output
    assert "Access token valid until 2027-01-15 03:00 EST" in result.output
    # A report for a person: no log lines mixed in, and no tokens.
    assert "run.start" not in result.output
    assert "stored-access-token" not in result.output
    assert "stored-refresh-token" not in result.output


@freeze_time(FROZEN)
def test_status_lists_failed_weigh_ins_and_flags_a_stale_sync(
    ready: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAX_ATTEMPTS", "2")
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    with Ledger(ready / "withings-scale-sync.db") as ledger:
        ledger.record_failed(weigh_in(101), "GarminApiError: HTTP 400", now)
        ledger.record_failed(weigh_in(202, 80.0), "GarminApiError: HTTP 400", now)
        ledger.record_failed(weigh_in(202, 80.0), "GarminApiError: still HTTP 400", now)
        ledger.mark_success(now - timedelta(hours=72))

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert "(3 days ago)  << STALE: more than 48 hours ago" in result.output
    assert "Fetch cursor:    not set" in result.output
    assert "0 synced, 0 skipped, 2 failed" in result.output
    assert (
        "101  2026-07-01 07:30  75.75kg (167.0lb)  (attempt 1 of 2; retried on the next run)"
        in result.output
    )
    assert "gave up after 2 attempts; `withings-scale-sync retry 202` to try again" in result.output
    assert "GarminApiError: still HTTP 400" in result.output


@freeze_time(FROZEN)
def test_status_with_an_unreadable_withings_token_file(ready: Path) -> None:
    (ready / "withings" / "tokens.json").write_text("{broken")

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 0, result.output
    assert "token file is unreadable" in result.output


# --- retry ----------------------------------------------------------------------------------


@pytest.fixture
def two_failed(configured: Path) -> Path:
    now = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)
    path = configured / "withings-scale-sync.db"
    with Ledger(path) as ledger:
        for grpid in (101, 202):
            ledger.record_failed(weigh_in(grpid), "GarminApiError: HTTP 400", now)
            ledger.record_failed(weigh_in(grpid), "GarminApiError: HTTP 400", now)
        ledger.record_synced(weigh_in(303), now)
    return path


def attempts(path: Path, grpid: int) -> int:
    with Ledger(path) as ledger:
        entry = ledger.get(grpid)
        assert entry is not None
        return entry.attempts


def test_retry_resets_one_failed_weigh_in(two_failed: Path) -> None:
    result = runner.invoke(app, ["retry", "101"])

    assert result.exit_code == 0, result.output
    assert "Reset weigh-in 101" in result.output
    assert (attempts(two_failed, 101), attempts(two_failed, 202)) == (0, 2)


def test_retry_all_failed(two_failed: Path) -> None:
    result = runner.invoke(app, ["retry", "--all-failed"])

    assert result.exit_code == 0, result.output
    assert "Reset 2 failed weigh-in(s)" in result.output
    assert (attempts(two_failed, 101), attempts(two_failed, 202)) == (0, 0)
    assert attempts(two_failed, 303) == 1

    again = runner.invoke(app, ["retry", "--all-failed"])
    assert again.exit_code == 0
    assert "Reset 2 failed" in again.output


def test_retry_all_failed_with_nothing_failed(configured: Path) -> None:
    result = runner.invoke(app, ["retry", "--all-failed"])

    assert result.exit_code == 0, result.output
    assert "There are no failed weigh-ins." in result.output


@pytest.mark.parametrize(("grpid", "state"), [("303", "synced"), ("999", "not in the ledger")])
def test_retry_refuses_a_weigh_in_that_has_not_failed(
    two_failed: Path, grpid: str, state: str
) -> None:
    result = runner.invoke(app, ["retry", grpid])

    assert result.exit_code == 1
    assert f"Weigh-in {grpid} is {state}" in result.output


@pytest.mark.parametrize("arguments", [["retry"], ["retry", "101", "--all-failed"]])
def test_retry_needs_exactly_one_target(two_failed: Path, arguments: list[str]) -> None:
    result = runner.invoke(app, arguments)

    assert result.exit_code == 2
    assert "--all-failed" in result.output
    assert attempts(two_failed, 101) == 2


def test_retry_refuses_to_run_while_the_data_directory_is_locked(two_failed: Path) -> None:
    with exclusive_lock(two_failed.parent / ".lock"):
        result = runner.invoke(app, ["retry", "101"])

    assert result.exit_code == 1
    assert "Suspend the CronJob" in result.output
    assert attempts(two_failed, 101) == 2


# --- doctor ---------------------------------------------------------------------------------


@pytest.fixture
def healthy(ready: Path, respx_mock: respx.MockRouter) -> Path:
    respx_mock.post(TOKEN_URL).respond(json=fixture("token_response.json"))
    return ready


def marks(output: str) -> dict[str, str]:
    """Check name -> PASS/FAIL/SKIP."""
    found = {}
    for line in output.splitlines():
        mark, _, rest = line.partition("  ")
        if mark in ("PASS", "FAIL", "SKIP"):
            found[rest.split(":")[0]] = mark
    return found


ALL_CHECKS = [
    "Configuration",
    "Data directory writable",
    "Ledger opens",
    "Withings tokens present",
    "Withings tokens refresh",
    "Withings API reachable",
    "Garmin session resumes",
    "Garmin upload consent",
    "Garmin weigh-ins readable",
]


@freeze_time(FROZEN)
def test_doctor_passes_every_check_and_keeps_the_refreshed_tokens(
    healthy: Path, respx_mock: respx.MockRouter
) -> None:
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 0, result.output
    assert marks(result.output) == dict.fromkeys(ALL_CHECKS, "PASS")
    assert "All checks passed." in result.output
    saved = WithingsTokenStore(healthy / "withings" / "tokens.json").load()
    assert saved is not None
    assert saved.refresh_token == "fixture-refresh-token-0001"
    probe = respx_mock.calls.last.request
    assert probe.headers["Authorization"] == "Bearer fixture-access-token-0001"
    assert form(probe)["lastupdate"] == str(
        int(datetime(2026, 7, 10, 12, 0, tzinfo=UTC).timestamp())
    )
    assert StubGarmin.instances[-1].uploads == []
    assert StubGarmin.instances[-1].days_requested == ["2026-07-10"]
    for secret in (
        "fixture-refresh-token-0001",
        "fixture-access-token-0001",
        "client-secret-value",
    ):
        assert secret not in result.output


def test_doctor_with_invalid_configuration_exits_2() -> None:
    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 2
    assert marks(result.output) == {"Configuration": "FAIL"}
    assert "WITHINGS_CLIENT_ID" in result.output


@freeze_time(FROZEN)
def test_doctor_without_withings_tokens_still_checks_garmin(healthy: Path) -> None:
    (healthy / "withings" / "tokens.json").unlink()

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert found["Withings tokens present"] == "FAIL"
    assert found["Withings tokens refresh"] == found["Withings API reachable"] == "SKIP"
    assert found["Garmin session resumes"] == found["Garmin weigh-ins readable"] == "PASS"
    assert "1 check(s) failed." in result.output
    assert "withings-scale-sync auth withings" in result.output


@freeze_time(FROZEN)
def test_doctor_reports_a_rejected_refresh_token(
    healthy: Path, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(TOKEN_URL).respond(json={"status": 401, "body": {}, "error": "invalid_token"})

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert (found["Withings tokens present"], found["Withings tokens refresh"]) == ("PASS", "FAIL")
    assert found["Withings API reachable"] == "SKIP"
    assert "withings-scale-sync auth withings" in result.output


@freeze_time(FROZEN)
def test_doctor_reports_withings_being_unreachable(
    healthy: Path, respx_mock: respx.MockRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli, "WithingsClient", lambda http, token: WithingsClient(http, token, sleep=lambda s: None)
    )
    respx_mock.post(MEASURE_URL).respond(503)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert (found["Withings tokens refresh"], found["Withings API reachable"]) == ("PASS", "FAIL")


@freeze_time(FROZEN)
def test_doctor_reports_an_expired_garmin_session(healthy: Path) -> None:
    StubGarmin.token_error = GarminConnectAuthenticationError("DI token refresh failed: 401")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert found["Withings API reachable"] == "PASS"
    assert found["Garmin session resumes"] == "FAIL"
    assert found["Garmin upload consent"] == found["Garmin weigh-ins readable"] == "SKIP"
    assert "withings-scale-sync auth garmin" in result.output


@freeze_time(FROZEN)
def test_doctor_reports_missing_upload_consent(healthy: Path) -> None:
    StubGarmin.consent = False

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert (found["Garmin session resumes"], found["Garmin upload consent"]) == ("PASS", "FAIL")


@freeze_time(FROZEN)
def test_doctor_reports_a_ledger_from_a_newer_version(healthy: Path) -> None:
    with Ledger(healthy / "withings-scale-sync.db"):
        pass
    with sqlite3.connect(healthy / "withings-scale-sync.db") as connection:
        connection.execute("UPDATE schema_version SET version = 99")
    connection.close()

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert marks(result.output)["Ledger opens"] == "FAIL"
    assert "Deploy a newer image" in result.output


@freeze_time(FROZEN)
def test_doctor_reports_a_data_directory_it_cannot_write_to(
    healthy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("read-only file system")

    monkeypatch.setattr(cli.tempfile, "NamedTemporaryFile", refuse)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert marks(result.output) == {"Configuration": "PASS", "Data directory writable": "FAIL"}


@freeze_time(FROZEN)
def test_doctor_while_another_process_holds_the_lock(
    healthy: Path, respx_mock: respx.MockRouter
) -> None:
    with exclusive_lock(healthy / ".lock"):
        result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert marks(result.output)["No other withings-scale-sync process running"] == "FAIL"
    # Nothing was refreshed behind the back of the process that holds the lock.
    assert not respx_mock.calls


@freeze_time(FROZEN)
def test_doctor_reports_a_corrupt_withings_token_file(healthy: Path) -> None:
    (healthy / "withings" / "tokens.json").write_text("{broken")

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    assert marks(result.output)["Withings tokens present"] == "FAIL"
    assert "not valid JSON" in result.output


@freeze_time(FROZEN)
def test_doctor_reports_garmin_calls_that_fail_after_the_session_resumes(
    healthy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(*args: Any, **kwargs: Any) -> None:
        raise http_error(503)

    monkeypatch.setattr(StubGarmin, "has_upload_consent", down)
    monkeypatch.setattr(StubGarmin, "get_daily_weigh_ins", down)

    result = runner.invoke(app, ["doctor"])

    assert result.exit_code == 1
    found = marks(result.output)
    assert found["Garmin session resumes"] == "PASS"
    assert found["Garmin upload consent"] == found["Garmin weigh-ins readable"] == "FAIL"
    assert "2 check(s) failed." in result.output


@freeze_time(FROZEN)
def test_status_with_a_ledger_from_a_newer_version_exits_1(ready: Path) -> None:
    with Ledger(ready / "withings-scale-sync.db"):
        pass
    with sqlite3.connect(ready / "withings-scale-sync.db") as connection:
        connection.execute("UPDATE schema_version SET version = 99")
    connection.close()

    result = runner.invoke(app, ["status"])

    assert result.exit_code == 1
    assert "Deploy a newer image" in result.output
