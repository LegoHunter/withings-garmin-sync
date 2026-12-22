"""Command-line entry point. More subcommands are added in later milestones."""

import sys
from datetime import UTC, datetime
from typing import Annotated

import typer

from scale_sync import __version__
from scale_sync.config import ConfigError, Settings, load_settings
from scale_sync.exit_codes import ExitCode
from scale_sync.locking import LockHeldError, exclusive_lock
from scale_sync.logging_setup import configure_logging, new_run_id
from scale_sync.tokens import WithingsTokenStore
from scale_sync.withings.auth import WithingsAuth, new_state, parse_redirect
from scale_sync.withings.client import new_http_client
from scale_sync.withings.errors import WithingsApiError, WithingsAuthError

app = typer.Typer(
    name="scale-sync",
    help="Sync Withings scale weigh-ins to Garmin Connect.",
    no_args_is_help=True,
    add_completion=False,
)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"scale-sync {__version__}")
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


auth_app = typer.Typer(help="Interactive sign-in to Withings and Garmin.", no_args_is_help=True)
app.add_typer(auth_app, name="auth")


def _fail(message: str, code: ExitCode) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(code)


def _start() -> Settings:
    """Load settings and set up logging, or exit 2 with a message naming the bad variables."""
    try:
        settings = load_settings()
    except ConfigError as exc:
        raise _fail(str(exc), ExitCode.INVALID_CONFIG) from None
    configure_logging(
        settings.log_level,
        settings.log_format,
        run_id=new_run_id(),
        secret_values=settings.secret_values(),
        stream=sys.stderr,
    )
    return settings


@auth_app.command("withings")
def auth_withings() -> None:
    """Authorize access to your Withings account (run once, and again after exit code 20)."""
    settings = _start()
    try:
        with exclusive_lock(settings.lock_path), new_http_client() as http:
            auth = WithingsAuth(
                http,
                client_id=settings.withings_client_id.get_secret_value(),
                client_secret=settings.withings_client_secret.get_secret_value(),
                redirect_uri=settings.withings_redirect_uri,
                store=WithingsTokenStore(settings.withings_tokens_path),
            )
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
        raise _fail(
            "Another scale-sync process is using the data directory. "
            "Suspend the CronJob and wait for any running job to finish, then try again.",
            ExitCode.UNEXPECTED_ERROR,
        ) from None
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
