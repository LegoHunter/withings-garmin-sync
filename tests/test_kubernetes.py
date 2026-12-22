"""The Kubernetes manifests: what the service, the runbook and the cluster's rules rely on."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from withings_scale_sync.config import load_settings

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "kubernetes" / "base"
IMAGE = "quay.io/tvattima/withings-garmin-sync"


def load(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def all_manifests() -> list[dict[str, Any]]:
    paths = [*BASE.glob("*.yaml"), *(ROOT / "kubernetes" / "optional").glob("*.yaml")]
    return [load(path) for path in paths if path.name != "kustomization.yaml"]


CRONJOB = load(BASE / "cronjob.yaml")
JOB = CRONJOB["spec"]["jobTemplate"]["spec"]
SYNC_POD = JOB["template"]["spec"]
TOOLBOX = load(BASE / "toolbox.yaml")
TOOLBOX_POD = TOOLBOX["spec"]["template"]["spec"]
PODS = pytest.mark.parametrize("pod", [SYNC_POD, TOOLBOX_POD], ids=["cronjob", "toolbox"])


def test_kustomization_lists_every_base_manifest() -> None:
    listed = set(load(BASE / "kustomization.yaml")["resources"])
    present = {path.name for path in BASE.glob("*.yaml")} - {"kustomization.yaml"}
    assert listed == present


def test_no_secret_manifest_is_shipped() -> None:
    # Secrets come from Infisical through External Secrets Operator (CLAUDE.md).
    assert "Secret" not in {manifest["kind"] for manifest in all_manifests()}


def test_configmap_is_valid_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    config = load(BASE / "configmap.yaml")["data"]
    for name, value in config.items():
        assert isinstance(value, str), f"{name} must be quoted"
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("WITHINGS_CLIENT_ID", "id")
    monkeypatch.setenv("WITHINGS_CLIENT_SECRET", "secret")

    settings = load_settings()

    assert str(settings.data_dir) in ("/data", "\\data")  # the image's default
    assert settings.log_format == "json"
    known = {name.upper() for name in type(settings).model_fields}
    assert set(config) <= known, "the ConfigMap sets a variable the service does not read"


def test_configmap_holds_no_secret_setting() -> None:
    config = load(BASE / "configmap.yaml")["data"]
    secret = {"WITHINGS_CLIENT_ID", "WITHINGS_CLIENT_SECRET", "HEALTHCHECK_URL", "GARMIN_PASSWORD"}
    assert not secret & set(config)


def test_external_secret_produces_the_variables_the_service_requires() -> None:
    external = load(BASE / "external-secret.yaml")
    spec = external["spec"]
    assert external["apiVersion"] == "external-secrets.io/v1"
    assert spec["secretStoreRef"] == {
        "name": "infisical-global-cluster-secret-store",
        "kind": "ClusterSecretStore",
    }
    assert spec["target"]["name"] == "withings-scale-sync-secrets"
    assert spec["target"]["deletionPolicy"] == "Retain"
    assert {entry["secretKey"] for entry in spec["data"]} == {
        "WITHINGS_CLIENT_ID",
        "WITHINGS_CLIENT_SECRET",
    }
    assert {entry["remoteRef"]["key"] for entry in spec["data"]} == {"withings-scale-sync"}
    # Never a *.yml secret: those are copied into every application pod of an environment.
    assert all(not entry["remoteRef"]["key"].endswith(".yml") for entry in spec["data"])


def test_healthcheck_secret_is_optional_everywhere() -> None:
    external = load(ROOT / "kubernetes" / "optional" / "healthcheck-external-secret.yaml")
    assert external["spec"]["target"]["name"] == "withings-scale-sync-healthcheck"
    assert [entry["secretKey"] for entry in external["spec"]["data"]] == ["HEALTHCHECK_URL"]
    assert external["spec"]["data"][0]["remoteRef"]["key"] == "withings-scale-sync"
    for pod in (SYNC_POD, TOOLBOX_POD):
        refs = [ref["secretRef"] for ref in pod["containers"][0]["envFrom"] if "secretRef" in ref]
        assert {"name": "withings-scale-sync-secrets"} in refs
        assert {"name": "withings-scale-sync-healthcheck", "optional": True} in refs


def test_cronjob_runs_hourly_without_overlap_or_retry() -> None:
    spec = CRONJOB["spec"]
    assert spec["schedule"] == "17 * * * *"
    assert spec["timeZone"] == "America/New_York"
    assert spec["concurrencyPolicy"] == "Forbid"
    assert "suspend" not in spec, "applying the manifests must not resume a suspended CronJob"
    assert JOB["backoffLimit"] == 0
    assert JOB["activeDeadlineSeconds"] == 600
    assert SYNC_POD["restartPolicy"] == "Never"
    container = SYNC_POD["containers"][0]
    assert container["args"] == ["run"]
    assert "command" not in container


def test_toolbox_is_off_by_default_and_only_sleeps() -> None:
    assert TOOLBOX["spec"]["replicas"] == 0
    assert TOOLBOX["spec"]["strategy"] == {"type": "Recreate"}
    container = TOOLBOX_POD["containers"][0]
    assert container["command"] == ["sleep", "infinity"]
    assert {"name": "LOG_FORMAT", "value": "text"} in container["env"]


@PODS
def test_pod_meets_the_restricted_security_standard(pod: dict[str, Any]) -> None:
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    (container,) = pod["containers"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }


@PODS
def test_pod_mounts_the_data_volume_and_a_writable_tmp(pod: dict[str, Any]) -> None:
    (container,) = pod["containers"]
    mounts = {mount["name"]: mount["mountPath"] for mount in container["volumeMounts"]}
    assert mounts == {"data": "/data", "tmp": "/tmp"}  # noqa: S108
    volumes = {volume["name"]: volume for volume in pod["volumes"]}
    assert volumes["data"]["persistentVolumeClaim"] == {"claimName": "withings-scale-sync-data"}
    assert "emptyDir" in volumes["tmp"]


@PODS
def test_pod_has_a_memory_limit_and_no_cpu_limit(pod: dict[str, Any]) -> None:
    resources = pod["containers"][0]["resources"]
    assert set(resources["limits"]) == {"memory"}
    assert set(resources["requests"]) == {"cpu", "memory"}


@PODS
def test_image_is_a_placeholder_the_deploy_script_replaces(pod: dict[str, Any]) -> None:
    # A tag that does not exist: applying the manifests without a digest cannot run anything.
    assert pod["containers"][0]["image"] == f"{IMAGE}:set-by-deploy"


def test_deploy_script_pins_that_image_by_digest() -> None:
    script = (ROOT / "kubernetes" / "deploy.sh").read_text(encoding="utf-8")
    assert f"image={IMAGE}" in script
    assert re.search(r"\^sha256:\[0-9a-f\]\{64\}\$", script)
    assert ":latest" not in script


def test_powershell_deploy_script_matches_the_bash_one() -> None:
    script = (ROOT / "kubernetes" / "deploy.ps1").read_text(encoding="utf-8")
    assert f"$image = '{IMAGE}'" in script
    assert "'^sha256:[0-9a-f]{64}$'" in script
    assert "../overlays/prod" in script
    assert ":latest" not in script


def test_pvc_is_the_claim_the_pods_mount() -> None:
    claim = load(BASE / "pvc.yaml")
    assert claim["metadata"]["name"] == "withings-scale-sync-data"
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert claim["spec"]["storageClassName"] == "local-path"


def test_namespace_enforces_restricted_pod_security() -> None:
    namespace = load(BASE / "namespace.yaml")
    assert namespace["metadata"]["name"] == "withings-scale-sync"
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    overlay = load(ROOT / "kubernetes" / "overlays" / "prod" / "kustomization.yaml")
    assert overlay["namespace"] == "withings-scale-sync"


def test_network_policy_allows_only_dns_and_https_out() -> None:
    spec = load(BASE / "networkpolicy.yaml")["spec"]
    assert spec["podSelector"] == {}
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    assert "ingress" not in spec
    ports = {(port["protocol"], port["port"]) for rule in spec["egress"] for port in rule["ports"]}
    assert ports == {("UDP", 53), ("TCP", 53), ("TCP", 443)}
    assert all("to" not in rule for rule in spec["egress"])


def test_alert_rules_name_the_cronjob() -> None:
    rules_file = ROOT / "kubernetes" / "monitoring" / "prometheus-rules.yaml"
    (group,) = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
    assert [rule["alert"] for rule in group["rules"]] == [
        "WithingsScaleSyncNotSucceeding",
        "WithingsScaleSyncNeverSucceeded",
    ]
    for rule in group["rules"]:
        assert 'namespace="withings-scale-sync", cronjob="withings-scale-sync"' in rule["expr"]
