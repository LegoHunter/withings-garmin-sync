"""The image and pipeline conventions other parts rely on (DESIGN.md §13, LCMS service standard)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTAINERFILE = (ROOT / "kubernetes" / "Containerfile").read_text(encoding="utf-8")
WORKFLOW = (ROOT / ".github" / "workflows" / "build-test-release.yml").read_text(encoding="utf-8")


def instructions(keyword: str) -> list[str]:
    return re.findall(rf"^{keyword}\s+(.*)$", CONTAINERFILE, flags=re.MULTILINE)


def test_image_runs_as_the_numeric_unprivileged_user() -> None:
    # Numeric, so Kubernetes can verify runAsNonRoot; the manifests use the same IDs.
    assert instructions("USER") == ["10001:10001"]


def test_image_default_command_is_the_sync_run() -> None:
    assert instructions("ENTRYPOINT") == ['["withings-scale-sync"]']
    assert instructions("CMD") == ['["run"]']


def test_both_stages_use_the_same_python_image() -> None:
    # The virtual environment links to the interpreter of the image it was built in.
    stages = [line for line in instructions("FROM") if "astral-sh/uv" not in line]
    assert [line.split()[0] for line in stages] == ["${PYTHON_IMAGE}", "${PYTHON_IMAGE}"]


def test_no_floating_latest_tags() -> None:
    for image in [*instructions("FROM"), *instructions("ARG PYTHON_IMAGE=")]:
        assert not image.endswith(":latest")
        assert "${" in image or ":" in image, f"{image} has no tag"
    assert ":latest" not in WORKFLOW


def test_dependencies_come_from_the_lock_file_without_dev_tools() -> None:
    syncs = [line for line in instructions("RUN") if line.startswith("uv sync")]
    assert len(syncs) == 2
    assert all("--frozen" in line and "--no-dev" in line for line in syncs)


def test_image_carries_the_labels_the_runbook_refers_to() -> None:
    for label in (
        "org.opencontainers.image.revision",
        "org.opencontainers.image.version",
        "io.legohunter.withings-scale-sync.garminconnect-version",
    ):
        assert label in CONTAINERFILE


def test_docker_and_podman_ignore_files_are_the_same() -> None:
    assert (ROOT / ".dockerignore").read_bytes() == (ROOT / ".containerignore").read_bytes()


def test_only_feature_images_expire() -> None:
    # A develop image is what a release promotes, so it must never expire.
    develop_branch, feature_branch = WORKFLOW.split('echo "tag=dev-$SHA"')[1].split("else")[:2]
    assert 'echo "labels="' in develop_branch
    assert "quay.expires-after" in feature_branch
