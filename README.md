# withings-scale-sync

Copies weigh-ins from a Withings scale to Garmin Connect. It is designed to run as a
Kubernetes CronJob. The full design is in [docs/DESIGN.md](docs/DESIGN.md).

The service is under construction; the operator runbook will replace this page when the
build is complete.

## Development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 if it is missing.

```sh
uv sync                      # create .venv from uv.lock
uv run withings-scale-sync --version
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest
```

## Container image

`kubernetes/Containerfile` builds the image the CronJob runs. To build and check it locally
(podman, or docker with `CONTAINER_TOOL=docker`):

```sh
podman build -f kubernetes/Containerfile -t withings-garmin-sync .
kubernetes/smoke-test.sh withings-garmin-sync
```

The smoke test runs the image the way the cluster will: as user `10001:10001`, with a
read-only root filesystem and only `/tmp` and `/data` writable.

The image's labels record the commit (`org.opencontainers.image.revision`) and the
`garminconnect` version (`io.legohunter.withings-scale-sync.garminconnect-version`), the dependency
most likely to need a bump after a change on Garmin's side.

## Build and release pipeline

`.github/workflows/build-test-release.yml`. Images go to
`quay.io/tvattima/withings-garmin-sync` and are `linux/arm64` only.

| Event | What runs | Image tag |
| --- | --- | --- |
| Push to `feature/**` | Tests, image build, smoke test, push | `<commit sha>`, expires after 26 weeks |
| Pull request into `develop` | Tests only | none |
| Push to `develop` (a merge) | Tests, the only image build for that commit, smoke test, push | `dev-<commit sha>`, never expires |
| Push to `main` (the merge of `develop`) | Tests, then no rebuild: the `develop` image gets two more tags and a GitHub Release is created | `prod-<main sha>` and `vYYYY.MM.DD` |

Release by merging a `develop` -> `main` pull request with a **merge commit**. The release job
refuses a `main` commit that is not such a merge or whose code differs from `develop`. The
GitHub Release names the image digest to deploy. Nothing is deployed by the pipeline.

## Kubernetes

The manifests are in `kubernetes/`, assembled with Kustomize. Everything runs in the
namespace `withings-scale-sync`.

| File | What it creates |
| --- | --- |
| `base/namespace.yaml` | The namespace, with Pod Security "restricted" enforced |
| `base/external-secret.yaml` | `ExternalSecret` that produces the Secret `withings-scale-sync-secrets` from Infisical |
| `base/configmap.yaml` | The non-secret settings |
| `base/pvc.yaml` | The 256Mi data volume `withings-scale-sync-data` (storage class `local-path`) |
| `base/cronjob.yaml` | The hourly sync, at 17 minutes past |
| `base/toolbox.yaml` | A Deployment with no replicas, started for sign-ins and for looking at the state |
| `base/networkpolicy.yaml` | Outbound DNS and HTTPS only; nothing inbound |
| `optional/healthcheck-external-secret.yaml` | Health-check pings; applied separately |
| `monitoring/prometheus-rules.yaml` | Alert rules to copy into `lego-server-configuration`; not applied from here |

### The secret in Infisical

Before the first deploy, create one secret in Infisical, project `legohunter.io`,
environment **Global**, path `/`, named `withings-scale-sync`, with this JSON as its value:

```json
{"client_id": "<Withings Client ID>", "client_secret": "<Withings Client Secret>"}
```

External Secrets Operator copies it into the Secret `withings-scale-sync-secrets`. No Secret manifest
exists in this repository. The Withings tokens and the Garmin session are not in Infisical:
they change as the service runs, so they live on the data volume.

### Deploying

`kubernetes/deploy.sh` applies the manifests with the image pinned by digest. The digest of a
version is in its GitHub Release.

```sh
kubernetes/deploy.sh sha256:<digest> --render   # print the manifests, contact no cluster
kubernetes/deploy.sh sha256:<digest> --diff     # show what would change
kubernetes/deploy.sh sha256:<digest>            # apply
```

It uses kubectl's current context, or the one named in `KUBECTL_CONTEXT`. Applying needs an
admin context. Applying again is safe: it keeps the data volume and leaves a suspended CronJob
suspended.

On a new data volume the CronJob fails with exit code 20 until the sign-ins are done. The
sign-in steps come with the operator runbook (milestone 10); in short, suspend the CronJob,
start the toolbox, run `withings-scale-sync auth withings`, `auth garmin` and `doctor` in it, stop the
toolbox, resume the CronJob.

```sh
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=1
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync status
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=0
```

### Alerting

A failed run is a failed Job. `monitoring/prometheus-rules.yaml` holds two rules for the
cluster's Prometheus, which alerts through Pushover: no successful run for three hours, and
a CronJob that has never succeeded. They are added to
`lego-server-configuration/prometheus/prometheus-alerting-values.yaml` by hand. Health-check
pings (`optional/healthcheck-external-secret.yaml`) are a second, independent route.

## Differences from the design

Places where the real Withings or Garmin APIs, or the owner's setup, differ from
`docs/DESIGN.md`.

### Name

The design calls the service `scale-sync`. It is named **`withings-scale-sync`** everywhere:
the command, the Python package (`withings_scale_sync`), the ledger file
(`withings-scale-sync.db`), the Kubernetes namespace and every resource in it, and the
Infisical secret. Read `scale-sync` in `docs/DESIGN.md` as `withings-scale-sync`. The
repository and the image keep the name `withings-garmin-sync`.

### Withings

Checked against the official OpenAPI specification behind
<https://developer.withings.com/api-reference/> (`https://developer.withings.com/openapi.yaml`)
and the developer guide, December 2026. The endpoints, parameters and measure type codes in
the design are all correct. The differences are:

- **The old refresh token is not invalidated immediately.** The design (§2.2) says a refresh
  invalidates the old refresh token at once. Withings documents that the old one "expires 8
  hours after new issuance or once the new access_token is used". The code keeps the design's
  stricter rule: the new tokens are saved before any other call, and a refresh is never retried
  once Withings has responded.
- **Token lifetimes.** Access tokens last 3 hours and refresh tokens 1 year. The service
  refreshes on every hourly run that finds the access token within 5 minutes of expiry, so the
  refresh token is renewed long before it can lapse.
- **A rejected refresh token does not always come back as an "authentication failed" status.**
  The documented authentication statuses are 100–102, 200 and 401, but Withings groups many
  errors under "invalid params". Any definite rejection of a refresh call is therefore treated
  as "re-authorization required" (exit 20). Timeouts (522), rate limiting (601) and HTTP 5xx are
  treated as "Withings unavailable" (exit 30) and the same refresh token is tried on the next
  run.
- **`lastupdate` and `startdate`/`enddate` are alternatives.** The reference says to use
  `lastupdate` "instead of startdate + enddate". Routine runs use `lastupdate`; backfill uses
  `startdate`/`enddate`.
- **The fetch cursor is the highest `modified` value seen**, which is what Withings recommends
  for `lastupdate`. Each measure group carries `date` (measured), `created` and `modified`.
- **`userid` is an integer** in the token response. It is stored as a string.
- **Requests ask only for the measure types the service uses** (`meastypes=1,5,6,8,76,77,88,170`),
  so groups holding only other data are not returned.
- **Withings also offers a signed token request** (nonce plus HMAC signature) as an alternative
  to sending the client secret. The service sends the client secret, as the design specifies.
- **Manual entries** are `attrib` 2 (entered manually) and 4 (entered at account creation).

Not yet verified against a live account: the exact status Withings returns for an expired
authorization code or a revoked refresh token, and whether guest weigh-ins are excluded under
`category=1` (§6.1). The first real `auth withings` and `backfill --dry-run` will show both.

### Garmin

Checked by reading the installed `garminconnect` 0.3.22 source, December 2026. Nothing here
has been run against a live Garmin account yet.

- **The upload call matches the design.** `Garmin.add_body_composition(timestamp, weight,
  percent_fat, percent_hydration, visceral_fat_mass, bone_mass, muscle_mass, basal_met,
  active_met, physique_rating, metabolic_age, visceral_fat_rating, bmi)` exists with that
  signature. It builds a FIT weight file and uploads it, so no FIT fallback is needed.
- **Garmin requires "upload consent".** Garmin refuses uploaded files (HTTP 412) until the
  account has agreed to let Garmin store and process uploaded data. This is not in the design.
  `auth garmin` checks for it and offers to grant it; once granted it cannot be withdrawn
  without deleting the account's data in Garmin Connect, so it asks first. A run that hits a
  missing consent stops with exit 21 and a message saying what to do.
- **The timestamp is sent with its UTC offset** (for example `2026-07-01T07:30:00-04:00`),
  computed from `TZ`. The library treats a timestamp without an offset as being in the Garmin
  profile's time zone, which need not match `TZ`, so the offset is always included.
- **The upload call does no error handling or retrying of its own**, unlike the library's read
  calls. The adapter maps 401/403 to "re-auth required", retries 429 up to three times (5 s
  then 15 s), and treats network errors and 5xx as "Garmin unavailable".
- **Session storage.** The library keeps its tokens in `/data/garmin/garmin_tokens.json`
  (mode 0600), refreshes the access token itself and writes rotated tokens back to that file.
  A new sign-in keeps the previous file as `garmin_tokens.json.prev`.
- **Token expiry.** Only the access token's expiry is readable (from the token itself). The
  library does not expose how long the refresh token lasts, so the date by which a new
  sign-in will be needed is unknown.
- **Existing weigh-ins** come from `Garmin.get_daily_weigh_ins(date)`. The adapter expects
  each entry to carry `weight` in grams and `timestampGMT` in epoch milliseconds, and fails
  loudly if an entry has a weight but no usable timestamp. The library does not document this
  shape; it is from knowledge of the Garmin weight service and must be confirmed on the first
  real run.
- **`visceral_fat_rating` is a whole number** in Garmin's FIT format, so the Withings visceral
  fat index is rounded. Weight is stored to 0.01 kg.
- **BMI is sent whenever `HEIGHT_M` is set**, including when `SYNC_BODY_COMPOSITION=false`.
  Without it, Garmin Connect shows a BMI it works out from the height in the Garmin profile.
- **Garmin labels muscle mass "Skeletal Muscle Mass".** Withings reports total muscle mass
  (measure type 76), which is roughly twice a true skeletal-muscle figure. The Withings value
  is sent unchanged, so Garmin shows the same number as the Withings app under a narrower
  label (for example 60.0 kg / 132.3 lbs at a body weight of 77.0 kg). This is deliberate:
  the number stays comparable with Withings, and no conversion between the two is reliable.

### Sync behaviour

- **Garmin is contacted only when there is something to upload.** The design's run flow resumes
  the Garmin session on every run. The service resumes it only once a weigh-in needs checking
  or uploading, so an hourly run with nothing new makes no Garmin calls. The cost is that an
  expired Garmin session is reported (exit 21) at the next weigh-in, not before it; `doctor`
  checks the session on demand.
- **The first run fetches by measurement date** (`startdate`/`enddate` from `SYNC_START_DATE` to
  now). Later runs fetch by `lastupdate` from the cursor minus the overlap.
- **Backfill does not move the cursor.** Its date window says nothing about what else changed
  since the last routine run.
- **A Garmin outage does not use up a weigh-in's attempts.** Failures caused by Garmin being
  down or rate-limiting are recorded but not counted towards `MAX_ATTEMPTS`; otherwise a
  ten-hour outage would permanently park every pending weigh-in. After three such failures in
  a row the run stops (exit 31) and the next run tries again.
- **Exit 31 versus exit 10.** A run exits 31 when Garmin was unavailable and nothing was
  uploaded, and 10 when some weigh-ins failed while others went through or the failure was
  specific to a weigh-in.
- **A weigh-in found already in Garmin is recorded as skipped (`duplicate_in_garmin`)** and is
  not checked against Garmin again.
- **Two readings within 2 minutes and 0.05 kg of each other are uploaded once**, because the
  second matches the first under the duplicate rule.
- **Extra counters in `run.end`:** `skipped_implausible`, `skipped_manual` and
  `skipped_max_attempts`, alongside the ones the design lists.
- **`--dry-run` checks duplicates against the ledger only.** It uses the fake Garmin uploader,
  as designed, so it cannot see weigh-ins that are in Garmin but not in the ledger.

### Operator commands and alerting

- **`doctor` really refreshes the Withings tokens.** That is the only proof the stored refresh
  token still works. The new tokens are saved as in a normal run, and `doctor` holds the run
  lock while it does so; if another process holds the lock it reports that as a failed check.
- **`doctor` has three checks the design does not list:** Garmin upload consent, reading
  today's weigh-ins from Garmin (the call the duplicate check depends on), and that no other
  withings-scale-sync process is running.
- **`doctor` exits 2 for invalid configuration and 1 for any other failed check.** It does not
  use the 20/21/30/31 codes; the failing lines say what to do.
- **`retry` takes the run lock**, and exits 1 for a weigh-in that is not in the failed state.
- **`status` shows only the access-token expiry for Garmin.** The library does not expose when
  the sign-in itself expires (see the Garmin section above).
- **Health-check pings are sent by `run` only.** `backfill`, `--dry-run` and a run that found
  the lock held send nothing. A failure is reported with `POST <URL>/fail` and the exit code in
  the body. Exit 10 (partial failure) is reported as a failure. A ping that cannot be delivered
  is logged and does not change the exit code.
- **The `run.start` config summary omits secret settings entirely** and adds
  `healthcheck_enabled` and `garmin_auto_login` flags in their place.

### Image and pipeline

The owner's cluster and CI conventions (the LCMS service standard in
`LegoHunter/lego-server-configuration`) replace parts of DESIGN.md §13 and §16.3.

- **`kubernetes/Containerfile`, not a root `Dockerfile`**, as in the LCMS service repositories.
- **`linux/arm64` only.** The design asks for a multi-arch image; the cluster is all arm64, so
  an amd64 image would have no user. The image is built on GitHub's arm64 runner with
  Buildah, not with `docker buildx` under emulation.
- **Images are pushed on every `feature/**` and `develop` push, not only on tags**, and to
  Quay.
- **Tags are `<sha>`, `dev-<sha>`, `prod-<sha>` and a date tag `vYYYY.MM.DD`**, not a semver
  tag. A release promotes the image built for `develop`; it is never rebuilt.
- **The package is installed into the virtual environment** (`uv sync --no-editable`), so the
  runtime stage copies only `/app/.venv`, not the source tree.
- **Extra runtime settings for a read-only root filesystem:** bytecode is compiled at build
  time, `HOME` is `/tmp`, and `DATA_DIR` defaults to `/data` in the image.
- **The CI workflow is `build-test-release.yml`**, which replaces the `ci.yml` of milestone 1.
- **One environment.** The LCMS SANDBOX/DEV/PROD progression is not used: there is one
  Withings account and one Garmin account.

### Kubernetes manifests

- **`ExternalSecret`, not `secret.example.yaml`** (DESIGN.md §14.1, §15.1). The Withings
  Client ID and Secret are read from Infisical by External Secrets Operator. There is no
  `deploy/secret.yaml` to fill in.
- **`HEALTHCHECK_URL` is in a second, optional Secret** (`withings-scale-sync-healthcheck`), because an
  `ExternalSecret` fails as a whole when one of its values is missing in Infisical.
- **`kubernetes/` with `base` and `overlays/prod`, not `deploy/`**, as in the LCMS service
  repositories.
- **The image is set by `kubernetes/deploy.sh` as a digest**, not by editing `<REGISTRY>` and
  `<TAG>` in `kustomization.yaml`. The committed manifests carry a tag that does not exist.
- **The toolbox is a Deployment with no replicas, not a Pod manifest** (§14.3). It is applied
  with everything else, so it always has the CronJob's image, and it is started and stopped
  with `kubectl scale`. It sleeps until stopped, not for an hour, and has the same
  read-only root filesystem and dropped capabilities as the CronJob.
- **The NetworkPolicy is always applied**, not optional (§14.4). It is by port; the cluster
  has no network plugin with host-name rules.
- **Added to the pods:** `automountServiceAccountToken: false` and a size limit on `/tmp`.
- **The namespace enforces Pod Security "restricted".**

### Configuration and storage

- `FAT_MIN_PCT` and `FAT_MAX_PCT` (defaults 2 and 70) are added. §6.1 asks for the body-fat
  plausibility bounds to be configurable but §9 does not list variables for them.
- The ledger has a `fat_free_mass_kg` column. §6.1 says fat-free mass is "stored only" but the
  §5.5 schema has no column for it.
- The data-directory lock uses `fcntl.flock` on Linux, as designed, and an equivalent `msvcrt`
  lock on Windows so the service can be developed and run there.
