"""The runbook must keep up with the program: every exit code and command is explained."""

import re
from pathlib import Path

import pytest
import typer.main

from withings_scale_sync.cli import app
from withings_scale_sync.config import Settings
from withings_scale_sync.exit_codes import ExitCode

ROOT = Path(__file__).resolve().parent.parent
README = (ROOT / "README.md").read_text(encoding="utf-8")


def section(title: str) -> str:
    """The text under one heading, up to the next heading of the same or a higher level."""
    match = re.search(rf"^(#+) {re.escape(title)}\n", README, flags=re.MULTILINE)
    assert match, f"README has no section '{title}'"
    rest = README[match.end() :]
    end = re.search(rf"^#{{1,{len(match.group(1))}}} ", rest, flags=re.MULTILINE)
    return rest[: end.start()] if end else rest


@pytest.mark.parametrize("code", list(ExitCode), ids=lambda code: code.name)
def test_every_exit_code_is_in_the_table(code: ExitCode) -> None:
    assert f"| `{int(code)}` |" in section("Exit codes")


def command_names() -> list[str]:
    names: list[str] = []
    group = typer.main.get_command(app)
    for name, command in group.commands.items():  # type: ignore[attr-defined]
        subcommands = getattr(command, "commands", None)
        names += [f"{name} {sub}" for sub in subcommands] if subcommands else [name]
    return names


def test_every_command_is_in_the_reference() -> None:
    names = command_names()
    assert {"run", "status", "doctor", "auth withings", "auth garmin"} <= set(names)
    commands = section("Commands")
    for name in names:
        assert f"| `{name}" in commands, f"`{name}` is missing from the Commands table"


def test_every_setting_is_in_the_reference() -> None:
    settings = section("Settings")
    for field in Settings.model_fields:
        assert f"`{field.upper()}`" in settings, f"{field.upper()} is missing from Settings"


def test_links_inside_the_page_point_at_a_heading() -> None:
    def anchor(heading: str) -> str:
        text = re.sub(r"[`*]", "", heading).strip().lower()
        return re.sub(r"[^a-z0-9 _-]", "", text).replace(" ", "-")

    anchors = {anchor(h) for h in re.findall(r"^#+ (.+)$", README, flags=re.MULTILINE)}
    for target in re.findall(r"\]\(#([^)]+)\)", README):
        assert target in anchors, f"link to #{target} has no heading"


def test_runbook_names_match_the_manifests() -> None:
    for name in (
        "cronjob withings-scale-sync",
        "deployment withings-scale-sync-toolbox",
        "deployment/withings-scale-sync-toolbox",
        "kubectl -n withings-scale-sync",
    ):
        assert name in README
    assert "under construction" not in README
