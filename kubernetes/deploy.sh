#!/usr/bin/env bash
# Applies withings-scale-sync to the cluster with the image pinned by digest, the way the LCMS pipeline
# deploys its services: a throwaway kustomization over overlays/prod that adds the digest.
#
#   kubernetes/deploy.sh sha256:<digest>            apply
#   kubernetes/deploy.sh sha256:<digest> --diff     show what would change, change nothing
#   kubernetes/deploy.sh sha256:<digest> --render   print the manifests, contact no cluster
#
# The digest is in the GitHub Release of the version to deploy. It uses kubectl's current context;
# set KUBECTL_CONTEXT to name another. Applying needs rights to create a namespace, so an admin
# context: the cluster's deploy runners cannot apply CronJobs.
#
# Applying again is safe. It leaves the data volume and a suspended CronJob as they are, and
# puts the toolbox back to zero replicas.
set -euo pipefail

image=quay.io/tvattima/withings-garmin-sync
digest=${1:-}
mode=${2:-apply}

if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
  echo "usage: kubernetes/deploy.sh sha256:<64 hex digits> [--diff|--render]" >&2
  exit 2
fi

here=$(cd "$(dirname "$0")" && pwd)
mkdir -p "$here/.deploy"
printf '%s\n' \
  'apiVersion: kustomize.config.k8s.io/v1beta1' \
  'kind: Kustomization' \
  'resources:' \
  '  - ../overlays/prod' \
  'images:' \
  "  - name: $image" \
  "    digest: $digest" > "$here/.deploy/kustomization.yaml"

kubectl=(kubectl)
if [ -n "${KUBECTL_CONTEXT:-}" ]; then kubectl+=(--context "$KUBECTL_CONTEXT"); fi

case "$mode" in
  --render)
    kubectl kustomize "$here/.deploy"
    ;;
  --diff)
    echo "Context: ${KUBECTL_CONTEXT:-$(kubectl config current-context)}" >&2
    # kubectl diff cannot compare against a namespace that does not exist (first deployment).
    if ! "${kubectl[@]}" get namespace withings-scale-sync >/dev/null 2>&1; then
      echo "The namespace withings-scale-sync does not exist yet, so nothing can be compared." >&2
      echo "A deploy would create all of this (nothing has been changed):" >&2
      "${kubectl[@]}" apply --dry-run=client -k "$here/.deploy"
      exit
    fi
    # kubectl diff exits 1 when there are differences; that is not a failure here.
    "${kubectl[@]}" diff -k "$here/.deploy" || [ $? -eq 1 ]
    ;;
  apply)
    echo "Context: ${KUBECTL_CONTEXT:-$(kubectl config current-context)}" >&2
    "${kubectl[@]}" apply -k "$here/.deploy"
    echo "Applied $image@$digest to namespace withings-scale-sync." >&2
    ;;
  *)
    echo "unknown option '$mode' (expected --diff or --render)" >&2
    exit 2
    ;;
esac
