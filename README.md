# scale-sync

Copies weigh-ins from a Withings scale to Garmin Connect. It is designed to run as a
Kubernetes CronJob. The full design is in [docs/DESIGN.md](docs/DESIGN.md).

The service is under construction; the operator runbook will replace this page when the
build is complete.

## Development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 if it is missing.

```sh
uv sync                      # create .venv from uv.lock
uv run scale-sync --version
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest
```

## Differences from the design

Places where the real Withings or Garmin APIs, or the owner's setup, differ from
`docs/DESIGN.md`.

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
  scale-sync process is running.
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

### Configuration and storage

- `FAT_MIN_PCT` and `FAT_MAX_PCT` (defaults 2 and 70) are added. §6.1 asks for the body-fat
  plausibility bounds to be configurable but §9 does not list variables for them.
- The ledger has a `fat_free_mass_kg` column. §6.1 says fat-free mass is "stored only" but the
  §5.5 schema has no column for it.
- The data-directory lock uses `fcntl.flock` on Linux, as designed, and an equivalent `msvcrt`
  lock on Windows so the service can be developed and run there.
