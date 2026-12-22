"""Command-line entry point."""

import getpass
import logging
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Annotated

import typer

from withings_scale_sync import __version__, health
from withings_scale_sync.config import ConfigError, Settings, load_settings
from withings_scale_sync.exit_codes import ExitCode
from withings_scale_sync.garmin.fake import FakeGarminUploader
from withings_scale_sync.garmin.port import (
    BACKFILL_INTERVAL_SECONDS,
    NORMAL_INTERVAL_SECONDS,
    GarminAuthError,
    GarminError,
    GarminUploader,
)
from withings_scale_sync.ledger import Ledger, LedgerError
from withings_scale_sync.locking import LockHeldError, exclusive_lock
from withings_scale_sync.logging_setup import add_secret_values, configure_logging, new_run_id
from withings_scale_sync.models import SyncStatus
from withings_scale_sync.sync import STALE_AFTER, SyncResult, run_sync
from withings_scale_sync.tokens import TokenStoreError, WithingsTokenStore
from withings_scale_sync.units import format_weight
from withings_scale_sync.withings.auth import WithingsAuth, new_state, parse_redirect
from withings_scale_sync.withings.client import WithingsClient, new_http_client
from withings_scale_sync.withings.errors import WithingsApiError, WithingsAuthError, WithingsError

if TYPE_CHECKING:
    import httpx

    from withings_scale_sync.garmin.garminconnect_adapter import GarminConnectUploader

log = logging.getLogger(__name__)

app = typer.Typer(
    name="withings-scale-sync",
    help="Sync Withings scale weigh-ins to Garmin Connect.",
    no_args_is_help=True,
    add_completion=False,
)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"withings-scale-sync {__version__}")
        raise typer.Exit


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the version and exit.",
        ),
    ] = False,
) -> None:
    """Sync Withings scale weigh-ins to Garmin Connect."""


LOCK_HELD_MESSAGE = (
    "Another withings-scale-sync process is using the data directory. "
    "Suspend the CronJob and wait for any running job to finish, then try again."
)

auth_app = typer.Typer(help="Interactive sign-in to Withings and Garmin.", no_args_is_help=True)
app.add_typer(auth_app, name="auth")


def _fail(message: str, code: ExitCode) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code)


def _start(*, quiet: bool = False) -> Settings:
    """Load settings and set up logging, or exit 2 with a message naming the bad variables.

    ``quiet`` is for commands whose output is a report for a person: only warnings and errors
    are logged, so the report is not interleaved with routine log events.
    """
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise _fail(str(exc), ExitCode.INVALID_CONFIG) from None
    level = settings.log_level
    if quiet and logging.getLevelName(level) < logging.WARNING:
        level = "WARNING"
    configure_logging(
        level,
        settings.log_format,
        run_id=new_run_id(),
        secret_values=settings.secret_values(),
        stream=sys.stderr,
    )
    return settings


def _withings_auth(settings: Settings, http: "httpx.Client") -> WithingsAuth:
    return WithingsAuth(
        http,
        client_id=settings.withings_client_id.get_secret_value(),
        client_secret=settings.withings_client_secret.get_secret_value(),
        redirect_uri=settings.withings_redirect_uri,
        store=WithingsTokenStore(settings.withings_tokens_path),
    )


@auth_app.command("withings")
def auth_withings() -> None:
    """Authorize access to your Withings account (run once, and again after exit code 20)."""
    settings = _start()
    try:
        with exclusive_lock(settings.lock_path), new_http_client() as http:
            auth = _withings_auth(settings, http)
            state = new_state()
            typer.echo("1. Open this link in a browser and approve access:\n")
            typer.echo(f"   {auth.authorize_url(state)}\n")
            typer.echo(
                "2. The browser is then sent to a page that will not load. That is expected.\n"
                "   Copy the whole address from the address bar and paste it here.\n"
                "   Be quick: the code in it is valid for only 30 seconds.\n"
            )
            pasted = typer.prompt("Redirect URL (or just the code)")
            code = parse_redirect(pasted, state)
            tokens = auth.exchange_code(code, datetime.now(UTC))
    except LockHeldError:
        raise _fail(LOCK_HELD_MESSAGE, ExitCode.UNEXPECTED_ERROR) from None
    except WithingsAuthError as exc:
        raise _fail(
            f"Withings authorization failed: {exc}", ExitCode.WITHINGS_REAUTH_REQUIRED
        ) from None
    except WithingsApiError as exc:
        raise _fail(f"Withings is unavailable: {exc}", ExitCode.WITHINGS_UNAVAILABLE) from None

    local_expiry = tokens.expires_at.astimezone(settings.zone)
    typer.echo(
        f"\nWithings is authorized. Tokens saved to {settings.withings_tokens_path}.\n"
        f"The access token is valid until {local_expiry:%Y-%m-%d %H:%M %Z} "
        "and is renewed automatically on each run."
    )


def _garmin_uploader(
    settings: Settings,
    *,
    prompt_credentials: Callable[[], tuple[str, str]] | None = None,
    prompt_mfa: Callable[[], str] | None = None,
    min_interval: float = NORMAL_INTERVAL_SECONDS,
) -> "GarminConnectUploader":
    # Imported here so that only commands that talk to Garmin load the Garmin library.
    from withings_scale_sync.garmin.garminconnect_adapter import GarminConnectUploader

    email, password = settings.garmin_email, settings.garmin_password
    return GarminConnectUploader(
        settings.garmin_dir,
        settings.zone,
        include_body_composition=settings.sync_body_composition,
        height_m=settings.height_m,
        email=None if email is None else email.get_secret_value(),
        password=None if password is None else password.get_secret_value(),
        prompt_credentials=prompt_credentials,
        prompt_mfa=prompt_mfa,
        min_interval=min_interval,
    )


def _prompt_garmin_credentials() -> tuple[str, str]:
    email = typer.prompt("Garmin email").strip()
    password = getpass.getpass("Garmin password (not shown, not stored): ")
    add_secret_values([password])
    return email, password


def _prompt_garmin_mfa() -> str:
    code = str(typer.prompt("Garmin verification code")).strip()
    add_secret_values([code])
    return code


@auth_app.command("garmin")
def auth_garmin() -> None:
    """Sign in to Garmin Connect (run once, and again after exit code 21)."""
    settings = _start()
    try:
        with exclusive_lock(settings.lock_path):
            uploader = _garmin_uploader(
                settings,
                prompt_credentials=_prompt_garmin_credentials,
                prompt_mfa=_prompt_garmin_mfa,
            )
            uploader.login_interactive()
            typer.echo(f"\nGarmin is signed in. Session saved to {uploader.token_path}.")
            if not uploader.has_upload_consent():
                typer.echo(
                    "\nGarmin will refuse uploaded weigh-ins until this account grants "
                    '"upload consent"\n(permission for Garmin to store and process uploaded '
                    "data). Once granted it cannot be\nwithdrawn without deleting the "
                    "account's data in Garmin Connect."
                )
                if typer.confirm("Grant upload consent now?", default=False):
                    uploader.grant_upload_consent()
                    typer.echo("Upload consent granted.")
                else:
                    typer.echo(
                        "Not granted. Uploads will fail until you agree to it in Garmin "
                        "Connect or run this command again."
                    )
    except LockHeldError:
        raise _fail(LOCK_HELD_MESSAGE, ExitCode.UNEXPECTED_ERROR) from None
    except GarminAuthError as exc:
        raise _fail(f"Garmin sign-in failed: {exc}", ExitCode.GARMIN_REAUTH_REQUIRED) from None
    except GarminError as exc:
        raise _fail(f"Garmin is unavailable: {exc}", ExitCode.GARMIN_UNAVAILABLE) from None


# --- run and backfill -----------------------------------------------------------------------


def _sync(
    settings: Settings,
    now: datetime,
    *,
    dry_run: bool,
    backfill: bool,
    since: date | None,
    until: date | None,
) -> tuple[ExitCode, SyncResult | None]:
    """Do the work of `run`/`backfill` and turn every outcome into an exit code."""
    try:
        with (
            exclusive_lock(settings.lock_path),
            Ledger(settings.ledger_path) as ledger,
            new_http_client() as http,
        ):
            if not dry_run:
                ledger.mark_run(now)
            # Refreshed tokens are saved even in a dry run: rotation leaves no choice.
            tokens = _withings_auth(settings, http).ensure_fresh(now)
            garmin: GarminUploader
            if dry_run:
                garmin = FakeGarminUploader(
                    tz=settings.zone,
                    include_body_composition=settings.sync_body_composition,
                    height_m=settings.height_m,
                )
            else:
                garmin = _garmin_uploader(
                    settings,
                    min_interval=BACKFILL_INTERVAL_SECONDS if backfill else NORMAL_INTERVAL_SECONDS,
                )
            result = run_sync(
                WithingsClient(http, tokens.access_token),
                garmin,
                ledger,
                settings,
                now,
                dry_run=dry_run,
                since=since,
                until=until,
            )
            return result.exit_code, result
    except LockHeldError:
        log.info("run.locked", extra={"detail": "another run holds the lock; nothing to do"})
        return ExitCode.OK, None
    except (WithingsAuthError, TokenStoreError) as exc:
        return _failed(exc, ExitCode.WITHINGS_REAUTH_REQUIRED), None
    except WithingsApiError as exc:
        return _failed(exc, ExitCode.WITHINGS_UNAVAILABLE), None
    except Exception as exc:
        log.exception("run.crashed", extra={"error_class": type(exc).__name__})
        return ExitCode.UNEXPECTED_ERROR, None


def _failed(exc: Exception, code: ExitCode) -> ExitCode:
    log.error("run.failed", extra={"error_class": type(exc).__name__, "detail": str(exc)})
    return code


def _run_command(
    *, command: str, dry_run: bool, since: date | None = None, until: date | None = None
) -> None:
    settings = _start()
    started = time.monotonic()
    now = datetime.now(UTC)
    log.info(
        "run.start",
        extra={
            "version": __version__,
            "command": command,
            "dry_run": dry_run,
            "since": None if since is None else since.isoformat(),
            "until": None if until is None else until.isoformat(),
            "config": settings.summary(),
        },
    )
    code, result = _sync(
        settings, now, dry_run=dry_run, backfill=command == "backfill", since=since, until=until
    )
    counts = {} if result is None else result.counts()
    log.log(
        logging.INFO if code is ExitCode.OK else logging.ERROR,
        "run.end",
        extra={
            **counts,
            "dry_run": dry_run,
            "duration_s": round(time.monotonic() - started, 2),
            "exit_code": int(code),
        },
    )
    # A run that found the lock held reports nothing: the run holding it will.
    locked = code is ExitCode.OK and result is None
    if command == "run" and not dry_run and not locked and settings.healthcheck_url is not None:
        health.ping(settings.healthcheck_url.get_secret_value(), int(code))
    if settings.log_format == "text" and result is not None:
        verb = "would upload" if dry_run else "uploaded"
        skipped = result.fetched - result.uploaded - result.failed
        typer.echo(
            f"\nFetched {result.fetched} from Withings: {verb} {result.uploaded}, "
            f"skipped {skipped}, failed {result.failed}. Exit code {int(code)}."
        )
    raise typer.Exit(code)


@app.command()
def run(
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Fetch from Withings and show what would be uploaded. Nothing goes to Garmin "
            "and the ledger is not changed.",
        ),
    ] = False,
) -> None:
    """Sync new weigh-ins from Withings to Garmin Connect. This is what the CronJob runs."""
    _run_command(command="run", dry_run=dry_run)


@app.command()
def backfill(
    since: Annotated[
        datetime,
        typer.Option("--since", formats=["%Y-%m-%d"], help="First day to import (YYYY-MM-DD)."),
    ],
    until: Annotated[
        datetime | None,
        typer.Option(
            "--until", formats=["%Y-%m-%d"], help="Last day to import (YYYY-MM-DD). Default: today."
        ),
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show what would be uploaded without uploading.")
    ] = False,
) -> None:
    """Import historical weigh-ins, at a gentler pace. Safe to repeat and to mix with `run`."""
    first, last = since.date(), None if until is None else until.date()
    if last is not None and last < first:
        raise _fail("--until must not be earlier than --since.", ExitCode.INVALID_CONFIG)
    _run_command(command="backfill", dry_run=dry_run, since=first, until=last)


# --- status ---------------------------------------------------------------------------------


def _ago(moment: datetime, now: datetime) -> str:
    seconds = int((now - moment).total_seconds())
    if seconds < 0:
        seconds = -seconds
        template = "in {}"
    else:
        template = "{} ago"
    if seconds < 90:
        amount = "about a minute"
    elif seconds < 90 * 60:
        amount = f"{round(seconds / 60)} minutes"
    elif seconds < 36 * 3600:
        amount = f"{round(seconds / 3600)} hours"
    else:
        amount = f"{round(seconds / 86400)} days"
    return template.format(amount)


def _when(moment: datetime | None, settings: Settings, now: datetime) -> str:
    if moment is None:
        return "never"
    return f"{moment.astimezone(settings.zone):%Y-%m-%d %H:%M %Z} ({_ago(moment, now)})"


def _withings_status(settings: Settings, now: datetime) -> str:
    try:
        tokens = WithingsTokenStore(settings.withings_tokens_path).load()
    except TokenStoreError as exc:
        return f"token file is unreadable ({exc}). Run `withings-scale-sync auth withings`."
    if tokens is None:
        return "not authorized. Run `withings-scale-sync auth withings`."
    return (
        f"authorized. Access token valid until {_when(tokens.expires_at, settings, now)}; "
        "it is renewed automatically."
    )


def _garmin_status(settings: Settings, now: datetime) -> str:
    uploader = _garmin_uploader(settings)
    if not uploader.token_path.exists():
        return "not signed in. Run `withings-scale-sync auth garmin`."
    expires_at = uploader.access_token_expires_at()
    expiry = (
        "Access token expiry is not readable"
        if expires_at is None
        else f"Access token valid until {_when(expires_at, settings, now)}"
    )
    return (
        f"session saved. {expiry}; it is renewed automatically. "
        "Garmin does not say when the sign-in itself expires."
    )


@app.command()
def status() -> None:
    """Show the last run, what has been synced, failed weigh-ins and sign-in state."""
    settings = _start(quiet=True)
    now = datetime.now(UTC)
    lines = [f"withings-scale-sync {__version__}", f"Data directory:  {settings.data_dir}", ""]
    if not settings.ledger_path.exists():
        lines.append("Ledger:          not created yet (no run has happened)")
    else:
        try:
            with Ledger(settings.ledger_path) as ledger:
                last_run, last_success = ledger.last_run_at, ledger.last_success_at
                cursor, counts, failed = ledger.cursor, ledger.counts_by_status(), ledger.failed()
        except LedgerError as exc:
            raise _fail(f"The ledger cannot be read: {exc}", ExitCode.UNEXPECTED_ERROR) from None
        stale = last_success is not None and now - last_success > STALE_AFTER
        lines += [
            f"Last run:        {_when(last_run, settings, now)}",
            f"Last success:    {_when(last_success, settings, now)}"
            + ("  << STALE: more than 48 hours ago" if stale else ""),
            "Fetch cursor:    "
            + (
                "not set (the next run starts from SYNC_START_DATE)"
                if cursor is None
                else _when(datetime.fromtimestamp(cursor, tz=UTC), settings, now)
            ),
            "",
            f"Weigh-ins:       {counts[SyncStatus.SYNCED]} synced, "
            f"{counts[SyncStatus.SKIPPED]} skipped, {counts[SyncStatus.FAILED]} failed",
        ]
        if failed:
            lines += ["", "Failed weigh-ins:"]
            for entry in failed:
                weigh_in = entry.weigh_in
                parked = entry.attempts >= settings.max_attempts
                state = (
                    f"gave up after {entry.attempts} attempts; "
                    f"`withings-scale-sync retry {weigh_in.grpid}` to try again"
                    if parked
                    else f"attempt {entry.attempts} of {settings.max_attempts}; "
                    "retried on the next run"
                )
                lines += [
                    f"  {weigh_in.grpid}  {weigh_in.local_time(settings.zone):%Y-%m-%d %H:%M}  "
                    f"{format_weight(weigh_in.weight_kg)}  ({state})",
                    f"      {entry.last_error or 'no error recorded'}",
                ]
    lines += [
        "",
        f"Withings:        {_withings_status(settings, now)}",
        f"Garmin:          {_garmin_status(settings, now)}",
    ]
    typer.echo("\n".join(lines))


# --- retry ----------------------------------------------------------------------------------


@app.command()
def retry(
    grpid: Annotated[
        int | None, typer.Argument(help="Withings group ID of one failed weigh-in.")
    ] = None,
    all_failed: Annotated[
        bool, typer.Option("--all-failed", help="Reset every failed weigh-in.")
    ] = False,
) -> None:
    """Make failed weigh-ins eligible again. They are uploaded by the next run."""
    if (grpid is None) == (not all_failed):
        raise _fail(
            "Give either one group ID (see `withings-scale-sync status`) or --all-failed.",
            ExitCode.INVALID_CONFIG,
        )
    settings = _start(quiet=True)
    try:
        with exclusive_lock(settings.lock_path), Ledger(settings.ledger_path) as ledger:
            if grpid is None:
                count = ledger.reset_all_failed()
                typer.echo(
                    f"Reset {count} failed weigh-in(s). They are retried on the next run."
                    if count
                    else "There are no failed weigh-ins."
                )
            elif ledger.reset_failed(grpid):
                typer.echo(f"Reset weigh-in {grpid}. It is retried on the next run.")
            else:
                entry = ledger.get(grpid)
                state = "not in the ledger" if entry is None else entry.status.value
                raise _fail(
                    f"Weigh-in {grpid} is {state}; only failed weigh-ins can be retried.",
                    ExitCode.UNEXPECTED_ERROR,
                )
    except LockHeldError:
        raise _fail(LOCK_HELD_MESSAGE, ExitCode.UNEXPECTED_ERROR) from None


# --- doctor ---------------------------------------------------------------------------------


class _Checks:
    """Prints one line per check as it finishes and remembers whether any failed."""

    def __init__(self) -> None:
        self.failed = 0

    def _line(self, mark: str, name: str, detail: str) -> None:
        typer.echo(f"{mark}  {name}" + (f": {detail}" if detail else ""))

    def passed(self, name: str, detail: str = "") -> None:
        self._line("PASS", name, detail)

    def fail(self, name: str, detail: str) -> None:
        self.failed += 1
        self._line("FAIL", name, detail)

    def skip(self, name: str, detail: str) -> None:
        self._line("SKIP", name, detail)


def _check_withings(checks: _Checks, settings: Settings, now: datetime) -> None:
    try:
        tokens = WithingsTokenStore(settings.withings_tokens_path).load()
    except TokenStoreError as exc:
        tokens = None
        checks.fail("Withings tokens present", str(exc))
    else:
        if tokens is None:
            checks.fail(
                "Withings tokens present", "none saved. Run `withings-scale-sync auth withings`."
            )
        else:
            checks.passed("Withings tokens present")
    if tokens is None:
        checks.skip("Withings tokens refresh", "no tokens")
        checks.skip("Withings API reachable", "no tokens")
        return
    with new_http_client() as http:
        try:
            # A real refresh: the only proof that the stored refresh token still works.
            tokens = _withings_auth(settings, http).refresh(tokens, now)
        except WithingsError as exc:
            checks.fail("Withings tokens refresh", str(exc))
            checks.skip("Withings API reachable", "token refresh failed")
            return
        checks.passed(
            "Withings tokens refresh",
            f"new access token valid until {_when(tokens.expires_at, settings, now)}",
        )
        try:
            # Asks for changes since this moment: a valid call that returns no data.
            WithingsClient(http, tokens.access_token).get_measure_groups(
                lastupdate=int(now.timestamp())
            )
        except WithingsError as exc:
            checks.fail("Withings API reachable", str(exc))
        else:
            checks.passed("Withings API reachable")


def _check_garmin(checks: _Checks, settings: Settings, now: datetime) -> None:
    uploader = _garmin_uploader(settings)
    try:
        uploader.resume()
    except GarminError as exc:
        checks.fail("Garmin session resumes", str(exc))
        checks.skip("Garmin upload consent", "no session")
        checks.skip("Garmin weigh-ins readable", "no session")
        return
    checks.passed("Garmin session resumes")
    try:
        if uploader.has_upload_consent():
            checks.passed("Garmin upload consent")
        else:
            checks.fail(
                "Garmin upload consent",
                "not granted, so uploads will be refused. Run `withings-scale-sync auth garmin`.",
            )
    except GarminError as exc:
        checks.fail("Garmin upload consent", str(exc))
    try:
        today = now.astimezone(settings.zone).date()
        found = len(uploader.list_existing(today))
    except GarminError as exc:
        checks.fail("Garmin weigh-ins readable", str(exc))
    else:
        checks.passed("Garmin weigh-ins readable", f"{found} recorded today")


@app.command()
def doctor() -> None:
    """Check configuration, storage and both sign-ins. Exits non-zero if any check fails."""
    checks = _Checks()
    try:
        settings = load_settings()
    except ConfigError as exc:
        checks.fail("Configuration", str(exc))
        raise typer.Exit(ExitCode.INVALID_CONFIG) from None
    settings = _start(quiet=True)
    checks.passed("Configuration")
    now = datetime.now(UTC)

    try:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=settings.data_dir, prefix=".doctor-"):
            pass
    except OSError as exc:
        checks.fail("Data directory writable", f"{settings.data_dir} ({type(exc).__name__})")
        _doctor_exit(checks)
    checks.passed("Data directory writable", str(settings.data_dir))

    try:
        with exclusive_lock(settings.lock_path):
            try:
                with Ledger(settings.ledger_path) as ledger:
                    checks.passed("Ledger opens", f"schema version {ledger.schema_version}")
            except (LedgerError, OSError, sqlite3.Error) as exc:
                checks.fail("Ledger opens", f"{type(exc).__name__}: {exc}")
            _check_withings(checks, settings, now)
            _check_garmin(checks, settings, now)
    except LockHeldError:
        checks.fail("No other withings-scale-sync process running", LOCK_HELD_MESSAGE)
    _doctor_exit(checks)


def _doctor_exit(checks: _Checks) -> None:
    if checks.failed:
        typer.echo(f"\n{checks.failed} check(s) failed.")
        raise typer.Exit(ExitCode.UNEXPECTED_ERROR)
    typer.echo("\nAll checks passed.")
    raise typer.Exit(ExitCode.OK)
