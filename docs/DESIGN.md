# Design Plan: `scale-sync` — Withings → Garmin Connect Weight Sync Service

**Status:** Draft for initial implementation
**Audience:** Claude Code (implementer) and the owner (operator)
**Date:** 2026-12-21

---

## 1. Purpose

Automatically copy weigh-ins from a **Withings BodyScan 2** smart scale into **Garmin Connect**, so weight and body composition appear alongside Garmin watch data (Venu 4) without manual entry or paid third-party apps.

The service runs as a **Kubernetes CronJob** on the owner's own cluster, polls the Withings cloud API for new measurements, and uploads each new weigh-in to Garmin Connect as a body composition entry.

### 1.1 Goals

- New weigh-ins appear in Garmin Connect within ~60 minutes of stepping on the scale.
- Weight is always synced. Body composition fields (body fat %, muscle mass, bone mass, hydration, visceral fat) are synced when available.
- Each Withings measurement is uploaded **exactly once** (idempotent; safe to re-run).
- A one-time **backfill** from a chosen start date (e.g., 2026-06-22).
- Runs unattended for months. When it breaks (it will — see §2.3), the failure is **loud and obvious**, and recovery is a short documented procedure.
- Zero recurring cost.

### 1.2 Non-goals (v1)

- Syncing in the other direction (Garmin → Withings).
- Syncing to anything other than Garmin Connect (no TrainerRoad, MyFitnessPal, MacroFactor, Apple Health).
- Blood pressure, heart rate, ECG, or other non-weight Withings data.
- A web UI. All interaction is via CLI and logs.
- Multi-user support. One Withings account → one Garmin account.
- Real-time sync via Withings webhooks (notify API). Polling is sufficient; webhooks are a possible v2 (§19).

---

## 2. Background and Constraints

### 2.1 Why not read from Apple Health?

The owner's scale data also lands in Apple Health, but Apple Health (HealthKit) data lives on the iPhone. There is no cloud API a server can read. The service must therefore read from the **Withings cloud API**, which is where the scale uploads data first.

### 2.2 Withings API (official, free)

- OAuth 2.0 with a developer application registered at the Withings Developer Portal.
- Free for personal use.
- **Refresh tokens rotate:** every token refresh returns a *new* refresh token and invalidates the old one. If the new token is not persisted, the integration permanently breaks until re-authorized. This is the most common failure mode of existing tools and must be handled carefully (§7.1).

### 2.3 Garmin Connect (no official personal API)

- Garmin offers no public upload API for individual users. The Garmin Health API is partner-only.
- Community libraries emulate the Garmin Connect mobile app's sign-in.
- Garmin changed its auth flow in 2026. This broke the `garth` library, which is now **deprecated**. The actively maintained option is **`python-garminconnect`** (`garminconnect` on PyPI), which re-implemented sign-in against the new flow.
- **Expect breakage.** When Garmin changes things again, the fix is usually "upgrade `garminconnect` and rebuild the image." The design isolates all Garmin-specific code behind one small interface (§5.3) so that swapping libraries is a contained change.
- This kind of unofficial access is a gray area under Garmin's terms of service. Low volume (a few calls per day) and personal use keep the risk low.

### 2.4 Prior art

- **`withings-sync`** (github.com/jaroslawhartman/withings-sync): mature open-source CLI and Docker image doing Withings → Garmin. v6.0.2 migrated from `garth` to `python-garminconnect`.
- This design builds a small purpose-built service instead of wrapping `withings-sync`, for:
  - explicit, atomic handling of Withings refresh-token rotation;
  - a durable sync ledger (SQLite) for idempotency and auditability;
  - clear exit codes and Kubernetes-native operation;
  - unit-testable code with a dry-run mode.
- **Implementer note:** read `withings-sync`'s source for reference on field mappings and the current Garmin upload call. Do not vendor its code.

---

## 3. High-Level Architecture

```mermaid
flowchart LR
    Scale[Withings BodyScan 2] -->|Wi-Fi upload| WCloud[(Withings Cloud)]
    subgraph K8s["Kubernetes namespace: scale-sync"]
        CJ[CronJob: scale-sync run] --> App[scale-sync container]
        App <--> PVC[(PVC /data:<br/>tokens + SQLite ledger)]
        Sec[Secret: Withings client creds] --> App
        CM[ConfigMap: settings] --> App
    end
    App -->|OAuth2, getmeas| WCloud
    App -->|unofficial API, body comp upload| GC[(Garmin Connect)]
    App -->|optional ping| HC[Healthchecks.io / webhook]
```

### 3.1 Run flow (one CronJob execution)

1. Load config, open SQLite ledger on the PVC, acquire a file lock.
2. **Withings:** load tokens. Refresh the access token if it is expired or near expiry. Persist the rotated refresh token atomically *before* making any other call.
3. Determine the fetch window: `lastupdate` cursor from the ledger, minus a safety overlap (default 24 h). On the first run, use `SYNC_START_DATE`.
4. Fetch measurement groups from Withings (`getmeas`), paginating as needed.
5. Normalize each group into a `WeighIn` domain object. Skip groups with no weight value.
6. Drop any `WeighIn` whose Withings `grpid` is already recorded as `synced` in the ledger.
7. **Garmin:** resume the stored session tokens. Upload each remaining `WeighIn` as a body composition entry, oldest first, throttled.
8. After each successful upload, record it in the ledger (`grpid`, timestamp, values, status).
9. Advance the cursor to the highest Withings `modified`/`date` value successfully processed.
10. Emit a summary log line and the optional health-check ping. Exit with a meaningful code (§11).

---

## 4. Technology Choices

| Concern | Choice | Notes |
|---|---|---|
| Language | Python 3.12 | Garmin community libraries are Python-first. |
| Packaging | `uv` + `pyproject.toml` | Lockfile committed. |
| HTTP (Withings) | `httpx` | Sync client, explicit timeouts, retries via `tenacity`. |
| Garmin | `garminconnect` (latest) | Pin a minimum version; record the exact version in the lockfile. |
| CLI | `typer` | Subcommands, see §10. |
| Config | `pydantic-settings` | Env vars, validated at startup. |
| State | SQLite (stdlib `sqlite3`) on the PVC | WAL mode; single writer guaranteed by CronJob concurrency policy plus file lock. |
| Logging | stdlib `logging` with JSON formatter | One JSON object per line, for `kubectl logs` and log shippers. |
| Tests | `pytest`, `respx` (httpx mocking), `freezegun` | No network in unit tests. |
| Lint/format/types | `ruff`, `mypy --strict` on `src/` | Enforced in CI. |
| Container | Multi-stage, `python:3.12-slim`, non-root | Multi-arch (amd64 + arm64). |

---

## 5. Components

### 5.1 Repository layout

```
scale-sync/
├── pyproject.toml
├── uv.lock
├── README.md                  # operator-facing quick start
├── Dockerfile
├── .dockerignore
├── .github/workflows/ci.yml   # lint, type-check, test, multi-arch build
├── src/scale_sync/
│   ├── __init__.py
│   ├── cli.py                 # typer app: run, auth, status, backfill, doctor
│   ├── config.py              # pydantic Settings
│   ├── logging_setup.py
│   ├── models.py              # WeighIn dataclass, enums
│   ├── units.py               # kg/lb conversions, Withings value decoding
│   ├── ledger.py              # SQLite schema, migrations, queries
│   ├── locking.py             # fcntl-based file lock on /data
│   ├── tokens.py              # atomic JSON token store
│   ├── withings/
│   │   ├── __init__.py
│   │   ├── auth.py            # authorize URL, code exchange, refresh
│   │   ├── client.py          # getmeas, pagination, error mapping
│   │   └── mapping.py         # meastype codes → WeighIn
│   ├── garmin/
│   │   ├── __init__.py
│   │   ├── port.py            # GarminUploader Protocol (the seam)
│   │   ├── garminconnect_adapter.py   # implementation using garminconnect
│   │   └── fake.py            # in-memory fake for tests and --dry-run
│   ├── sync.py                # orchestration (run flow in §3.1)
│   └── health.py              # optional healthcheck ping
├── tests/
│   ├── fixtures/              # recorded/anonymized Withings JSON responses
│   ├── test_units.py
│   ├── test_withings_mapping.py
│   ├── test_withings_auth.py
│   ├── test_tokens.py
│   ├── test_ledger.py
│   └── test_sync.py
└── deploy/
    ├── kustomization.yaml
    ├── namespace.yaml
    ├── pvc.yaml
    ├── configmap.yaml
    ├── secret.example.yaml     # template only; real secret never committed
    ├── cronjob.yaml
    ├── toolbox-pod.yaml        # for interactive auth / debugging
    └── networkpolicy.yaml      # optional egress restriction
```

### 5.2 Withings client

**Endpoints** (verify against current Withings docs at implementation time):

| Purpose | Method / URL | Key params |
|---|---|---|
| Authorize (browser) | `GET https://account.withings.com/oauth2_user/authorize2` | `response_type=code`, `client_id`, `scope=user.metrics`, `redirect_uri`, `state` |
| Exchange code | `POST https://wbsapi.withings.net/v2/oauth2` | `action=requesttoken`, `grant_type=authorization_code`, `client_id`, `client_secret`, `code`, `redirect_uri` |
| Refresh | `POST https://wbsapi.withings.net/v2/oauth2` | `action=requesttoken`, `grant_type=refresh_token`, `client_id`, `client_secret`, `refresh_token` |
| Get measures | `POST https://wbsapi.withings.net/measure` | `action=getmeas`, `category=1` (real measures), `lastupdate` *or* `startdate`/`enddate`, `offset` for pagination; bearer token |

**Behavior requirements:**

- Withings returns HTTP 200 with a JSON `status` field. `status == 0` is success; any other value is an error. Map known auth errors (e.g., invalid/expired token) to `WithingsAuthError` and everything else to `WithingsApiError` including the status code.
- Handle pagination: when the response has `more == 1`, repeat with the returned `offset`.
- Measurement values are encoded as `value × 10^unit`. Decode with `Decimal` to avoid float drift, then convert to `float` at the domain boundary.
- Timeouts: connect 10 s, read 30 s. Retry transient failures (network errors, HTTP 5xx, Withings rate-limit status) with exponential backoff, max 3 attempts. **Never** retry a refresh-token call after the server has responded, because the old refresh token may already be invalidated (§7.1).
- Refresh proactively when the access token expires within 5 minutes.

### 5.3 Garmin uploader (the seam)

Define a narrow protocol so the Garmin library can be swapped without touching sync logic:

```python
class GarminUploader(Protocol):
    def login_interactive(self) -> None: ...          # used only by `auth garmin`
    def resume(self) -> None: ...                     # load stored session; raise GarminAuthError if invalid
    def upload(self, weigh_in: WeighIn) -> None: ...  # raise GarminAuthError / GarminApiError
    def list_existing(self, day: date) -> list[ExistingWeighIn]: ...  # for duplicate protection
```

**`garminconnect_adapter.py` requirements:**

- Use the library's token-store support to persist session tokens under `/data/garmin/`. Interactive login must support MFA (prompt on stdin).
- For upload, use the library's body composition call (historically `Garmin.add_body_composition(timestamp, weight, percent_fat, percent_hydration, visceral_fat_mass, bone_mass, muscle_mass, basal_met, active_met, physique_rating, metabolic_age, visceral_fat_rating, bmi)`). **Verify the current method name and signature in the installed version.** If it is unavailable, fall back to generating a FIT weight file and uploading it the way `withings-sync` does.
- Pass the timestamp in the local time zone of the measurement (`TZ`, default `America/New_York`) as Garmin expects. Verify in Garmin Connect that the entry lands on the correct day and time, especially for early-morning weigh-ins.
- Throttle uploads to at most 1 per second, and to at most 1 per 3 seconds during backfill.
- Map 401/403 and token failures to `GarminAuthError`. Map 429 to a backoff-and-retry (max 3), then `GarminApiError`.

**`fake.py`:** records uploads in memory; used by unit tests and by `--dry-run`.

### 5.4 Sync engine (`sync.py`)

A pure orchestration function that depends only on interfaces:

```python
def run_sync(
    withings: WithingsClient,
    garmin: GarminUploader,
    ledger: Ledger,
    settings: Settings,
    now: datetime,
    dry_run: bool = False,
    since: date | None = None,   # backfill override
) -> SyncResult: ...
```

`SyncResult` contains: `fetched`, `skipped_already_synced`, `skipped_no_weight`, `skipped_duplicate_in_garmin`, `uploaded`, `failed`, and per-item errors. The CLI turns this into logs and an exit code.

**Rules:**

- Process oldest → newest.
- A single item's upload failure does not abort the run. Record it as `failed` with the error and continue; it is retried on the next run. **Exception:** a `GarminAuthError` aborts the run immediately, since every later item would fail the same way.
- Advance the cursor only up to the newest item before the first unprocessed failure, so a failed item is always re-fetched next time.
- **Duplicate protection beyond the ledger:** before uploading, call `garmin.list_existing(day)` (one call per distinct day, cached for the run). Skip if an entry exists within ±2 minutes and ±0.05 kg. This protects against a lost or reset ledger. Make it configurable (`GARMIN_DEDUP_CHECK=true`).

### 5.5 Ledger (`ledger.py`)

SQLite at `/data/scale-sync.db`, WAL mode, schema versioned with a `schema_version` table and simple forward-only migrations.

```sql
CREATE TABLE weigh_ins (
    withings_grpid      INTEGER PRIMARY KEY,
    measured_at_utc     TEXT    NOT NULL,   -- ISO 8601
    weight_kg           REAL    NOT NULL,
    fat_ratio_pct       REAL,
    fat_mass_kg         REAL,
    muscle_mass_kg      REAL,
    bone_mass_kg        REAL,
    hydration_kg        REAL,
    visceral_fat_index  REAL,
    source_attrib       INTEGER,            -- Withings attrib (device vs manual)
    status              TEXT    NOT NULL CHECK (status IN ('synced','failed','skipped')),
    skip_reason         TEXT,
    attempts            INTEGER NOT NULL DEFAULT 0,
    last_error          TEXT,
    first_seen_at       TEXT    NOT NULL,
    synced_at           TEXT
);

CREATE TABLE kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);  -- holds 'withings_cursor', 'last_success_at', 'last_run_at'
```

- After `MAX_ATTEMPTS` (default 10) failures, an item stays `failed` and is no longer retried automatically. It shows up in `status` output and can be retried with `scale-sync retry <grpid>`.

### 5.6 Token store (`tokens.py`)

- JSON files: `/data/withings/tokens.json` (owned by this code) and `/data/garmin/` (owned by the Garmin library).
- **Atomic writes:** write to a temp file in the same directory, `fsync` it, `os.replace` it over the target, then `fsync` the directory.
- File mode `0600`. Directory mode `0700`.
- Keep the previous Withings token file as `tokens.json.prev` for forensic debugging. Never load it automatically.

---

## 6. Data Mapping

### 6.1 Withings `meastype` → domain fields

Verify codes against the current Withings API reference.

| Withings meastype | Meaning | Unit | `WeighIn` field | Sent to Garmin as |
|---|---|---|---|---|
| 1 | Weight | kg | `weight_kg` (**required**) | `weight` (kg) |
| 6 | Fat ratio | % | `fat_ratio_pct` | `percent_fat` |
| 8 | Fat mass | kg | `fat_mass_kg` | used to derive `percent_fat` if type 6 is missing |
| 76 | Muscle mass | kg | `muscle_mass_kg` | `muscle_mass` (kg) |
| 77 | Hydration (body water) | kg | `hydration_kg` | `percent_hydration` = `hydration_kg / weight_kg × 100` |
| 88 | Bone mass | kg | `bone_mass_kg` | `bone_mass` (kg) |
| 170 | Visceral fat index | index | `visceral_fat_index` | `visceral_fat_rating` |
| 5 | Fat-free mass | kg | stored only | not sent |

- **BMI:** compute from `weight_kg` and `HEIGHT_M` (config) if set; otherwise omit.
- Fields not provided by Withings (basal/active metabolic rate, metabolic age, physique rating) are sent as `None`.
- **Unit handling:** all internal values are kg. The owner thinks in pounds, so logs show both, e.g., `weight=75.75kg (167.0lb)`. Garmin displays in the account's preferred units, so uploads always use kg.
- **Plausibility guard:** skip (status `skipped`, reason `implausible`) any weight outside `[30, 300]` kg or any body fat outside `[2, 70]` %, so a guest or a pet on the scale doesn't pollute Garmin. Make the bounds configurable.
- **Manual entries:** Withings `attrib` distinguishes device measurements from user-entered ones. Sync both by default; `SYNC_MANUAL_ENTRIES=false` restricts to device measurements.
- **Multiple users on one scale:** out of scope. The Withings account is assumed to belong to the owner only. Unassigned "guest" measurements are not returned under `category=1` for the account. Verify this.

### 6.2 Time handling

- Withings `date` is a Unix epoch (UTC). Store as UTC ISO 8601 in the ledger.
- Convert to `TZ` (default `America/New_York`, DST-aware via `zoneinfo`) for the Garmin upload and for log display.

---

## 7. Authentication and Token Lifecycle

### 7.1 Withings

**Initial authorization** (`scale-sync auth withings`, run interactively once):

1. Print the authorize URL with a random `state`.
2. The owner opens it in a browser, logs in, and approves.
3. Withings redirects to `WITHINGS_REDIRECT_URI` with `?code=...&state=...`. The redirect target does not need to work. Recommended value: `http://localhost:8765/callback`, registered in the Withings developer app. The owner copies the full URL from the browser's address bar after the redirect fails to load.
4. The CLI prompts for that URL (or just the code), validates `state`, exchanges the code, and atomically saves the tokens.
5. Note: authorization codes expire within ~30 seconds. The prompt flow must be quick, and the error message on expiry should say to try again.

**Refresh (every run):**

1. Hold the `/data` file lock.
2. If the access token expires within 5 minutes, call refresh **once**.
3. On success, **immediately** write the new access + refresh token atomically, before any other API call.
4. If the refresh response was received but the write fails, log the new tokens' fingerprints (never the tokens), exit with code `20`, and alert. Re-auth will be needed.
5. If the refresh call fails with an invalid-token status, exit with code `20` (`WITHINGS_REAUTH_REQUIRED`).
6. If the refresh call fails with a network error and **no response was received**, it is safe to retry once.

### 7.2 Garmin

**Initial login** (`scale-sync auth garmin`, run interactively once):

1. Prompt for the Garmin email and password (password via `getpass`; never echoed or logged).
2. Prompt for the MFA code if Garmin asks for one.
3. Save the session tokens to `/data/garmin/`.
4. **The password is not stored anywhere.**

**Every run:** resume from stored tokens. If they are invalid or expired, exit with code `21` (`GARMIN_REAUTH_REQUIRED`).

**Design decision:** the Garmin password is deliberately **not** stored in a Kubernetes Secret. Automatic re-login would usually fail on MFA anyway, and keeping the password out of the cluster removes the biggest security risk. The cost is a manual re-auth (~2 minutes) whenever the Garmin session expires. Session lifetime under the 2026 auth flow is unknown; log the token expiry if the library exposes it, and surface it in `scale-sync status`.

*Optional, off by default:* if `GARMIN_EMAIL` and `GARMIN_PASSWORD` are present in the environment and the account has no MFA, attempt an automatic re-login once before exiting with `21`.

---

## 8. Concurrency and Locking

- CronJob `concurrencyPolicy: Forbid`.
- Additionally, an exclusive non-blocking `fcntl.flock` on `/data/.lock`. If the lock is held, log and exit `0` (another run is in progress; not an error).
- The PVC is `ReadWriteOnce`. The toolbox pod and the CronJob must not run at the same time; the runbook says to suspend the CronJob first (§15).

---

## 9. Configuration

All via environment variables, validated by `pydantic-settings` at startup. Invalid config → exit `2` with a clear message.

| Variable | Required | Default | Description |
|---|---|---|---|
| `WITHINGS_CLIENT_ID` | yes | — | From the Withings developer app (Secret) |
| `WITHINGS_CLIENT_SECRET` | yes | — | From the Withings developer app (Secret) |
| `WITHINGS_REDIRECT_URI` | yes | `http://localhost:8765/callback` | Must match the app registration exactly |
| `DATA_DIR` | no | `/data` | PVC mount path |
| `TZ` | no | `America/New_York` | Time zone for Garmin timestamps and logs |
| `SYNC_START_DATE` | no | 7 days ago | Earliest date for the first-ever run |
| `LOOKBACK_OVERLAP_HOURS` | no | `24` | Overlap re-fetched each run to catch late-arriving data |
| `HEIGHT_M` | no | unset | Enables BMI calculation |
| `SYNC_BODY_COMPOSITION` | no | `true` | `false` = weight only |
| `SYNC_MANUAL_ENTRIES` | no | `true` | Include manually entered Withings weights |
| `GARMIN_DEDUP_CHECK` | no | `true` | Check Garmin for an existing entry before upload |
| `WEIGHT_MIN_KG` / `WEIGHT_MAX_KG` | no | `30` / `300` | Plausibility bounds |
| `MAX_ATTEMPTS` | no | `10` | Per-item retry cap |
| `HEALTHCHECK_URL` | no | unset | e.g., a healthchecks.io ping URL (Secret) |
| `LOG_LEVEL` | no | `INFO` | |
| `LOG_FORMAT` | no | `json` | `json` or `text` (text for interactive use) |
| `GARMIN_EMAIL` / `GARMIN_PASSWORD` | no | unset | Optional auto re-login (§7.2); discouraged |

---

## 10. CLI Specification

Entry point: `scale-sync`.

| Command | Purpose |
|---|---|
| `scale-sync run [--dry-run]` | Normal sync (what the CronJob runs). `--dry-run` fetches from Withings and prints what would be uploaded, using the fake Garmin uploader; it does **not** write to the ledger and **does** persist refreshed Withings tokens (required by rotation). |
| `scale-sync backfill --since YYYY-MM-DD [--until YYYY-MM-DD] [--dry-run]` | One-time historical import with slower throttling. Idempotent with `run`. |
| `scale-sync auth withings` | Interactive Withings OAuth (§7.1). |
| `scale-sync auth garmin` | Interactive Garmin login with MFA (§7.2). |
| `scale-sync status` | Human-readable summary: last run, last success, cursor, counts by status, failed items, token expiry info for both services. |
| `scale-sync retry <grpid> \| --all-failed` | Reset failed items to be retried on the next run. |
| `scale-sync doctor` | Checks: config valid, `/data` writable, ledger opens, Withings tokens present and refreshable, Garmin session resumes, Withings API reachable. Prints pass/fail per check. Non-zero exit if any fail. |

---

## 11. Error Handling and Exit Codes

| Exit code | Meaning | Operator action |
|---|---|---|
| `0` | Success (including "nothing new" and "another run holds the lock") | none |
| `1` | Unexpected error (bug) | read logs, file an issue |
| `2` | Invalid configuration | fix ConfigMap/Secret |
| `10` | Partial success: some items failed, will retry | usually none; check if it persists |
| `20` | Withings re-auth required | run `auth withings` (§15.3) |
| `21` | Garmin re-auth required | run `auth garmin` (§15.3) |
| `30` | Withings API unavailable after retries | none; retried next run |
| `31` | Garmin API unavailable after retries | none; retried next run |

- Exit codes `20` and `21` must be **non-zero** so the Kubernetes Job is marked failed and alerting fires.
- Exit code `10` is non-zero by design, so repeated partial failures are visible.
- Set `backoffLimit: 0` on the Job template: never retry inside the same schedule tick. The next scheduled run is the retry.

---

## 12. Observability

### 12.1 Logs

JSON lines, one per event, with fields: `ts`, `level`, `event`, `run_id`, plus context. Required events:

- `run.start` (version, config summary without secrets)
- `withings.token.refreshed` (new expiry; token fingerprint = first 6 chars of SHA-256)
- `withings.fetch.done` (count, window)
- `weighin.uploaded` (grpid, local time, weight in kg and lb, which body comp fields were sent)
- `weighin.skipped` (grpid, reason)
- `weighin.failed` (grpid, error class, message)
- `run.end` (all `SyncResult` counts, duration, exit code)

**Never log** access tokens, refresh tokens, passwords, MFA codes, or client secrets. Add a logging filter that redacts any value from a secret-bearing field name, plus a unit test proving it.

### 12.2 Alerting (pick at least one; document both)

1. **Healthchecks.io (recommended, free tier):** ping `HEALTHCHECK_URL` on success, and `HEALTHCHECK_URL/fail` with the exit code on failure. Configure the check to alert by email/push if no success ping arrives for 3 hours. This also catches the case where the CronJob never runs at all.
2. **Kubernetes-native:** if the cluster runs kube-prometheus-stack, alert on `kube_job_status_failed{namespace="scale-sync"} > 0`, plus a staleness rule on the CronJob's last successful time.

### 12.3 Staleness self-check

On each run, if `last_success_at` is older than 48 h, log `run.stale` at `WARNING` level even when the current run succeeds. This catches silent problems such as an empty Withings response caused by an account change.

---

## 13. Container Image

- Multi-stage `Dockerfile`:
  - Builder stage: `python:3.12-slim` + `uv`; `uv sync --frozen --no-dev` into `/app/.venv`.
  - Runtime stage: `python:3.12-slim`, copy the venv and source; run as `uid 10001`, `gid 10001`.
- `ENTRYPOINT ["scale-sync"]`, `CMD ["run"]`.
- No shell needed at runtime, but keep `python:3.12-slim` (not distroless) so `kubectl exec` works in the toolbox for interactive auth.
- `HEALTHCHECK` not needed (Job, not a long-running service).
- Build **multi-arch** (`linux/amd64`, `linux/arm64`) with `docker buildx`, since home clusters are often Raspberry Pi or other ARM boards.
- Tag images with the git SHA plus a semver tag. Never deploy `:latest`.
- Label with OCI annotations including the `garminconnect` version, since that's the most likely thing to need bumping.

---

## 14. Kubernetes Deployment

All manifests live in `deploy/`, assembled with Kustomize. Placeholders in `<ANGLE_BRACKETS>` are filled in by the operator.

### 14.1 Namespace, PVC, ConfigMap, Secret

```yaml
# namespace.yaml
apiVersion: v1
kind: Namespace
metadata:
  name: scale-sync
---
# pvc.yaml
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: scale-sync-data
  namespace: scale-sync
spec:
  accessModes: ["ReadWriteOnce"]
  storageClassName: <STORAGE_CLASS>   # e.g., local-path on k3s
  resources:
    requests:
      storage: 256Mi
---
# configmap.yaml
apiVersion: v1
kind: ConfigMap
metadata:
  name: scale-sync-config
  namespace: scale-sync
data:
  TZ: "America/New_York"
  WITHINGS_REDIRECT_URI: "http://localhost:8765/callback"
  SYNC_START_DATE: "2026-06-22"
  LOG_LEVEL: "INFO"
  LOG_FORMAT: "json"
  # HEIGHT_M: "1.78"
---
# secret.example.yaml  (copy to secret.yaml, fill in, DO NOT COMMIT; add to .gitignore)
apiVersion: v1
kind: Secret
metadata:
  name: scale-sync-secrets
  namespace: scale-sync
type: Opaque
stringData:
  WITHINGS_CLIENT_ID: "<from Withings developer portal>"
  WITHINGS_CLIENT_SECRET: "<from Withings developer portal>"
  HEALTHCHECK_URL: "<optional healthchecks.io ping URL>"
```

Recommend (but don't require) SOPS or Sealed Secrets if the owner keeps manifests in git.

### 14.2 CronJob

```yaml
apiVersion: batch/v1
kind: CronJob
metadata:
  name: scale-sync
  namespace: scale-sync
spec:
  schedule: "17 * * * *"            # hourly at :17
  timeZone: "America/New_York"
  concurrencyPolicy: Forbid
  startingDeadlineSeconds: 900
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 5
  jobTemplate:
    spec:
      backoffLimit: 0
      activeDeadlineSeconds: 600
      ttlSecondsAfterFinished: 86400
      template:
        spec:
          restartPolicy: Never
          securityContext:
            runAsNonRoot: true
            runAsUser: 10001
            runAsGroup: 10001
            fsGroup: 10001
            seccompProfile:
              type: RuntimeDefault
          containers:
            - name: scale-sync
              image: <REGISTRY>/scale-sync:<TAG>
              args: ["run"]
              envFrom:
                - configMapRef:
                    name: scale-sync-config
                - secretRef:
                    name: scale-sync-secrets
              volumeMounts:
                - name: data
                  mountPath: /data
                - name: tmp
                  mountPath: /tmp
              securityContext:
                allowPrivilegeEscalation: false
                readOnlyRootFilesystem: true
                capabilities:
                  drop: ["ALL"]
              resources:
                requests:
                  cpu: 50m
                  memory: 96Mi
                limits:
                  memory: 256Mi
          volumes:
            - name: data
              persistentVolumeClaim:
                claimName: scale-sync-data
            - name: tmp
              emptyDir: {}
```

### 14.3 Toolbox pod (for interactive auth and debugging)

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: scale-sync-toolbox
  namespace: scale-sync
spec:
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    fsGroup: 10001
  containers:
    - name: toolbox
      image: <REGISTRY>/scale-sync:<TAG>
      command: ["sleep", "3600"]
      stdin: true
      tty: true
      envFrom:
        - configMapRef: { name: scale-sync-config }
        - secretRef: { name: scale-sync-secrets }
      env:
        - name: LOG_FORMAT
          value: text
      volumeMounts:
        - { name: data, mountPath: /data }
  volumes:
    - name: data
      persistentVolumeClaim:
        claimName: scale-sync-data
```

### 14.4 Optional NetworkPolicy

Allow egress only to DNS plus HTTPS (TCP 443). Hostname-level restriction needs a CNI that supports FQDN policies (e.g., Cilium); document it as optional.

---

## 15. Operator Runbook

Produce this as `README.md` in the repo, in plain step-by-step language.

### 15.1 One-time Withings developer setup

1. Sign in at the Withings Developer Portal and create an application (personal/public API integration).
2. Set the callback URL to `http://localhost:8765/callback`.
3. Copy the Client ID and Client Secret into `deploy/secret.yaml`.

### 15.2 First deployment

1. Build and push the image; set `<REGISTRY>` and `<TAG>` in `kustomization.yaml`.
2. `kubectl apply -k deploy/` (this creates the CronJob, which will fail with exit `20` until auth is done; that's expected).
3. Suspend the CronJob: `kubectl -n scale-sync patch cronjob scale-sync -p '{"spec":{"suspend":true}}'`.
4. Start the toolbox: `kubectl apply -f deploy/toolbox-pod.yaml`.
5. `kubectl -n scale-sync exec -it scale-sync-toolbox -- scale-sync auth withings` and follow the prompts.
6. `kubectl -n scale-sync exec -it scale-sync-toolbox -- scale-sync auth garmin` and follow the prompts, including MFA.
7. `kubectl -n scale-sync exec -it scale-sync-toolbox -- scale-sync doctor` (all checks should pass).
8. `... -- scale-sync backfill --since 2026-06-22 --dry-run`, review the output, then run it again without `--dry-run`.
9. Spot-check a few dates in Garmin Connect for correct day, time, and values.
10. Delete the toolbox pod and un-suspend the CronJob.

### 15.3 When an alert fires

- **Exit 20 (Withings re-auth):** steps 3–5, then 7 and 10 above.
- **Exit 21 (Garmin re-auth):** steps 3–4, 6–7, 10.
- **Exit 1, or Garmin errors after a Garmin-side change:** bump `garminconnect` to the latest version, rebuild, redeploy, run `doctor`.
- **Exit 10 repeatedly:** `scale-sync status` to see which items fail and why.

---

## 16. Testing Strategy

### 16.1 Unit tests (no network; must run in CI)

- `units.py`: Withings value decoding (`value × 10^unit`) including negative units; kg ↔ lb.
- `withings/mapping.py`: fixture responses → `WeighIn` objects; missing body comp fields; fat % derived from fat mass; hydration % calculation; implausible values skipped; manual-entry filtering.
- `withings/auth.py` (with `respx`): code exchange; refresh success persists **both** new tokens before anything else; refresh with invalid-token status → `WithingsAuthError`; no retry after a response is received.
- `tokens.py`: atomic write (simulate a crash between temp write and replace → original intact); file permissions `0600`.
- `ledger.py`: migrations from empty; insert/update; cursor advance; `MAX_ATTEMPTS` behavior.
- `sync.py` (with `FakeGarminUploader`):
  - happy path; second run uploads nothing (idempotency);
  - one item fails → others still uploaded → cursor doesn't pass the failed item → next run retries it;
  - `GarminAuthError` mid-run → stops, exit code 21;
  - Garmin dedup check skips an item already present;
  - oldest-first ordering;
  - DST boundary timestamps (`freezegun` around 2026-03-08 and 2026-11-01);
  - backfill window and throttling parameters.
- Logging redaction: secrets never appear in captured log output.
- Coverage target: ≥ 85% on `src/scale_sync/` excluding `garminconnect_adapter.py`.

### 16.2 Contract checks (manual, before first deploy)

- `scale-sync doctor` against real accounts.
- `backfill --dry-run` against real Withings data, compared by eye with the Withings app.
- Upload **one** real weigh-in to Garmin; confirm in the Garmin Connect app (day, time, weight, body fat %, muscle mass), then run the full backfill.

### 16.3 CI (`.github/workflows/ci.yml`)

`ruff check`, `ruff format --check`, `mypy --strict src/`, `pytest`, then a multi-arch image build (push only on tags).

---

## 17. Security Considerations

- Garmin password never stored (default design); only session tokens on the PVC.
- Withings client secret and optional health-check URL in a Kubernetes Secret; `secret.yaml` git-ignored.
- PVC contents are effectively credentials: restrict namespace RBAC; files `0600`.
- Container runs non-root, read-only root filesystem, all capabilities dropped, seccomp `RuntimeDefault`.
- Logs are redacted and tested (§12.1).
- Dependencies pinned via `uv.lock`; enable Dependabot or Renovate for `garminconnect` updates, since staying current is also how breakages get fixed.
- Health data is personal: no telemetry, no third-party services beyond Withings, Garmin, and the optional health-check pinger (which receives no health data, only a ping).

---

## 18. Implementation Plan (milestones for Claude Code)

Work in this order. Each milestone ends with passing tests and a commit.

1. **Scaffold:** repo layout, `pyproject.toml`, `uv` lockfile, ruff/mypy/pytest config, CI workflow, empty CLI with `--version`.
2. **Domain + units + config:** `models.py`, `units.py`, `config.py`, logging with redaction. Tests.
3. **Token store + ledger + locking:** atomic JSON store, SQLite schema/migrations, flock. Tests.
4. **Withings client:** auth (authorize URL, code exchange, refresh with rotation), `getmeas` with pagination, mapping. Fixture-based tests. `auth withings` command.
5. **Garmin port + fake + adapter:** protocol, fake, `garminconnect` adapter (verify current API for login with MFA, token store, body composition upload, listing existing weigh-ins). `auth garmin` command.
6. **Sync engine:** `run_sync` with all rules in §5.4. Full test matrix from §16.1. `run` and `backfill` commands with `--dry-run`.
7. **Operator commands:** `status`, `retry`, `doctor`. Exit codes (§11). Health-check pings.
8. **Container:** Dockerfile, multi-arch build, non-root, read-only filesystem verified by running the image locally with `--read-only`.
9. **Kubernetes manifests:** everything in §14 with Kustomize; `kubectl apply --dry-run=server` (or `kubeconform`) passes.
10. **README runbook:** §15 written for a non-developer, including how to read `status` output.

---

## 19. Acceptance Criteria

- [ ] Stepping on the scale results in a Garmin Connect weight entry within ~60 minutes, on the correct local date and time, with weight within 0.05 kg of the Withings value.
- [ ] Body fat %, muscle mass, bone mass, and hydration % appear in Garmin when the scale provides them.
- [ ] Running `scale-sync run` twice in a row uploads nothing the second time.
- [ ] Deleting the ledger and re-running does **not** create duplicates in Garmin (dedup check).
- [ ] Backfill from 2026-06-22 completes without duplicates or rate-limit failures.
- [ ] Revoking Withings access produces exit `20`, a failed Job, and an alert within one schedule interval.
- [ ] An invalid Garmin session produces exit `21`, a failed Job, and an alert.
- [ ] No secret or token appears in any log output (verified by test and by grepping real logs).
- [ ] Container runs as non-root with a read-only root filesystem.
- [ ] All CI checks pass; coverage target met.

---

## 20. Open Questions and Assumptions

To be answered by the owner before or during deployment. The implementation should not block on them; it uses the placeholders and defaults shown.

| # | Question | Default assumption |
|---|---|---|
| 1 | Which Kubernetes distribution, and what CPU architecture (amd64 / arm64)? | Build multi-arch; manifests are distribution-agnostic. |
| 2 | Which container registry? | `<REGISTRY>` placeholder (GHCR works well and is free). |
| 3 | Which StorageClass? | `<STORAGE_CLASS>` placeholder. |
| 4 | Does the Garmin account have MFA enabled? | Yes; interactive login supports it. |
| 5 | Which alerting route: healthchecks.io or Prometheus? | healthchecks.io. |
| 6 | Owner height for BMI? | Unset; BMI omitted. |
| 7 | Backfill start date? | 2026-06-22 (start of tracking). |
| 8 | Are weights already in Garmin for some dates (entered manually or via another path)? | Possibly; dedup check is on by default. Consider whether the owner wants old manual entries deleted first. |

---

## 21. Future Enhancements (v2+)

- Withings notify webhooks for near-instant sync (requires a publicly reachable HTTPS endpoint, e.g., via Cloudflare Tunnel).
- Optional Prometheus metrics endpoint via a Pushgateway.
- Additional destinations (e.g., TrainerRoad, Intervals.icu) behind the same port pattern used for Garmin.
- A small weekly summary (trend weight, change vs. last week) posted to a notification channel.

---

## Appendix A: Notes for the Implementer (Claude Code)

- **Verify third-party APIs against live docs and installed library source before coding against them.** Withings endpoint parameters, meastype codes, and especially the `garminconnect` method names/signatures (login with MFA, token persistence, body composition upload, listing weigh-ins) may differ from what this document states. Where they differ, follow the real API and note the deviation in the README.
- Keep `garminconnect`-specific code inside `garmin/garminconnect_adapter.py` only. Nothing else imports it.
- Never make real network calls in unit tests.
- Prefer small, reviewable commits that match the milestones in §18.
- When in doubt between "fail loudly" and "silently continue," fail loudly. The main lesson from existing tools is that silent breakage goes unnoticed for weeks.
