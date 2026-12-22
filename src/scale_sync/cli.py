"""Command-line entry point. Subcommands are added in later milestones."""

from typing import Annotated

import typer

from scale_sync import __version__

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
