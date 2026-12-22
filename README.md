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

### Configuration and storage

- `FAT_MIN_PCT` and `FAT_MAX_PCT` (defaults 2 and 70) are added. §6.1 asks for the body-fat
  plausibility bounds to be configurable but §9 does not list variables for them.
- The ledger has a `fat_free_mass_kg` column. §6.1 says fat-free mass is "stored only" but the
  §5.5 schema has no column for it.
- The data-directory lock uses `fcntl.flock` on Linux, as designed, and an equivalent `msvcrt`
  lock on Windows so the service can be developed and run there.
