from importlib.metadata import version

from typer.testing import CliRunner

from scale_sync import __version__
from scale_sync.cli import app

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
