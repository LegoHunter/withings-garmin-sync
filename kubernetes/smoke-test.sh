#!/usr/bin/env bash
# Checks a built withings-scale-sync image the way the cluster will run it: as the image's own numeric
# user, with a read-only root filesystem and only /tmp and /data writable.
#
#   kubernetes/smoke-test.sh <image> [expected-architecture]
#
# Uses podman, or docker when CONTAINER_TOOL=docker. Makes no network calls.
set -euo pipefail

image=${1:?usage: smoke-test.sh <image> [expected-architecture]}
expected_arch=${2:-}
tool=${CONTAINER_TOOL:-podman}

run() { "$tool" run --rm --read-only --tmpfs /tmp --tmpfs /data:mode=1777 "$@"; }
fail() { echo "FAIL: $1" >&2; exit 1; }

if [ -n "$expected_arch" ]; then
  arch=$("$tool" image inspect "$image" --format '{{.Architecture}}')
  [ "$arch" = "$expected_arch" ] || fail "image architecture is $arch, expected $expected_arch"
  echo "ok   architecture $arch"
fi

version=$(run "$image" --version)
[[ "$version" == withings-scale-sync\ * ]] || fail "--version printed '$version'"
echo "ok   $version"

ids=$(run --entrypoint python "$image" -c 'import os; print(os.getuid(), os.getgid())')
[ "$ids" = "10001 10001" ] || fail "runs as '$ids', expected '10001 10001'"
echo "ok   runs as $ids"

# The Garmin library has compiled dependencies; importing it proves they exist for this platform.
run --entrypoint python "$image" -c 'import withings_scale_sync.garmin.garminconnect_adapter, zoneinfo; zoneinfo.ZoneInfo("America/New_York")'
echo "ok   Garmin library and time zone data load"

code=0; run "$image" doctor >/dev/null 2>&1 || code=$?
[ "$code" = 2 ] || fail "doctor without configuration exited $code, expected 2"
echo "ok   missing configuration exits 2"

status=$(run -e WITHINGS_CLIENT_ID=smoke -e WITHINGS_CLIENT_SECRET=smoke "$image" status)
grep -q 'Data directory:  /data' <<<"$status" || fail "status did not report /data: $status"
echo "ok   status reads /data"

default=$("$tool" image inspect "$image" --format '{{json .Config.Entrypoint}} {{json .Config.Cmd}}')
[ "$default" = '["withings-scale-sync"] ["run"]' ] || fail "entrypoint and command are $default"
echo "ok   default command is withings-scale-sync run"
