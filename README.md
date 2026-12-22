# withings-scale-sync

Copies each weigh-in from a Withings scale to Garmin Connect: weight, and the body
composition figures the scale measures (body fat, muscle mass, bone mass, water).

It runs by itself, once an hour, as a Kubernetes CronJob on the homelab cluster. It needs
attention only when one of its two sign-ins expires or something outside it changes. This
page is the operator runbook: how to set it up, how to tell whether it is working, and what
to do when it is not.

- [How it works](#how-it-works)
- [Words used on this page](#words-used-on-this-page)
- [Part 1: One-time setup](#part-1-one-time-setup)
- [Part 2: First deployment](#part-2-first-deployment)
- [Part 3: Checking that it works](#part-3-checking-that-it-works)
- [Part 4: When an alert fires](#part-4-when-an-alert-fires)
- [Part 5: Routine jobs](#part-5-routine-jobs)
- [Reference](#reference)
- [Differences from the design](#differences-from-the-design)

The full design is in [docs/DESIGN.md](docs/DESIGN.md). The design calls the service
`scale-sync`; it is the same thing.

## How it works

1. Every hour, at 17 minutes past, the cluster starts the program.
2. It asks Withings for weigh-ins that are new since the last run.
3. For each one it checks whether Garmin already has it, and uploads it if not.
4. It writes down what it did in a small database, the **ledger**, so that nothing is
   uploaded twice and a failed upload is tried again on the next run.

A weigh-in normally shows in Garmin Connect within about an hour of stepping on the scale,
with the time you actually weighed in.

The program keeps three things on a small disk in the cluster, the **data volume**: the
ledger, the Withings sign-in and the Garmin sign-in. If that disk is lost, you sign in to
both services again and nothing else is lost: the weigh-ins already in Garmin are recognised
and not uploaded a second time.

## Words used on this page

| Word | Meaning |
| --- | --- |
| CronJob | The cluster's schedule. It starts one **job** (one run of the program) every hour. |
| Suspended | The schedule is paused. No runs start until it is resumed. |
| Toolbox | A copy of the program that does nothing until you type a command into it. Used for signing in and for looking at the state. Off unless you start it. |
| Ledger | The program's record of every weigh-in it has seen and what happened to it. |
| Exit code | The number a run finishes with. `0` means fine. Every other number names a problem ([list](#exit-codes)). |
| Sign-in | Permission for the program to use your Withings or Garmin account. Each is stored on the data volume and is renewed automatically until the service ends it. |

Every command on this page is typed in a terminal on a computer that has `kubectl` set up for
the cluster with an administrator context. Nearly all of them start with
`kubectl -n withings-scale-sync` and work the same in PowerShell and in Bash. Deploying is
the exception: there is one script for each, `kubernetes\deploy.ps1` for PowerShell and
`kubernetes/deploy.sh` for Bash. On Windows use PowerShell, not WSL, unless WSL has its own
access to the cluster.

## Part 1: One-time setup

Do these once. Skip any that are already done.

### 1.1 Register a Withings application

Withings gives access to your data only through a registered "application". It is free.

1. Sign in at <https://developer.withings.com/dashboard/> with your Withings account.
2. Create an application. Choose the **Public API integration** kind and the environment
   that matches your account's region.
3. Set the **callback URL** to exactly `http://localhost:8765/callback`.
4. Withings shows a **Client ID** and a **Client Secret**. Keep the page open for the next
   step.

### 1.2 Put the Client ID and Secret in Infisical

The cluster reads them from Infisical. They are never written in this repository or in a
Kubernetes file.

1. In Infisical, open the project `legohunter.io`, environment **Global**, path `/`.
2. Create a secret named `withings-scale-sync` with this as its value, replacing the two
   placeholders:

   ```json
   {"client_id": "<Withings Client ID>", "client_secret": "<Withings Client Secret>"}
   ```

### 1.3 Have your Garmin sign-in ready

You need your Garmin Connect email and password, and the device that receives your Garmin
verification codes if two-step verification is on. The password is typed once during
sign-in and is not stored.

## Part 2: First deployment

The whole thing takes about fifteen minutes. Steps 5 and 6 are the two sign-ins.

**1. Find the version to deploy.** Open the newest release at
<https://github.com/LegoHunter/withings-garmin-sync/releases> and copy the line that starts
with `sha256:` from its "Image" section. That is the **digest**: the exact build to run.

**2. Deploy it.** From a copy of this repository, in PowerShell:

```powershell
kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin -Diff     # optional: show what will be created
kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin
```

`lcms-admin` is the name of the administrator context on the owner's workstation
(`kubectl config get-contexts` lists them). In Bash the same is
`KUBECTL_CONTEXT=lcms-admin kubernetes/deploy.sh sha256:<digest> --diff`, then without
`--diff`.

This creates the namespace, the data volume, the hourly schedule and the toolbox (off).

**3. Pause the schedule.** Until the sign-ins are done, every run would fail.

```sh
kubectl -n withings-scale-sync patch cronjob withings-scale-sync -p "spec: {suspend: true}"
```

**4. Start the toolbox** and wait until it is ready:

```sh
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=1
kubectl -n withings-scale-sync rollout status deployment withings-scale-sync-toolbox
```

If it does not become ready, see [The toolbox does not start](#the-toolbox-does-not-start).

**5. Sign in to Withings.**

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync auth withings
```

It prints a long link. Then:

1. Open the link in a browser and approve access.
2. The browser is sent to a page that does not load. **That is expected.** Copy the whole
   address from the browser's address bar.
3. Paste it into the terminal and press Enter. Be quick: the code inside that address is
   valid for 30 seconds. If you are too slow, run the command again.

It ends with `Withings is authorized.`

**6. Sign in to Garmin.**

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync auth garmin
```

Type your Garmin email, then your password (nothing shows while you type it), then the
verification code if Garmin asks for one. It ends with `Garmin is signed in.`

The first time, it may also ask `Grant upload consent now?`. Garmin refuses uploaded data
until the account has agreed to let Garmin store and process it. Answer `y` to agree.
Garmin does not let this be withdrawn later without deleting the account's data.

**7. Check everything.**

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync doctor
```

Every line should start with `PASS`, ending with `All checks passed.` If a line starts with
`FAIL`, it says what to do; fix that before going on.

```text
PASS  Configuration
PASS  Data directory writable: /data
PASS  Ledger opens: schema version 1
PASS  Withings tokens present
PASS  Withings tokens refresh: new access token valid until 2026-12-22 13:05 EST (in 3 hours)
PASS  Withings API reachable
PASS  Garmin session resumes
PASS  Garmin upload consent
PASS  Garmin weigh-ins readable: 0 recorded today

All checks passed.
```

**8. Import the history.** First a rehearsal that uploads nothing, then the real thing.
Use the day of your first weigh-in you want in Garmin:

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync backfill --since 2026-06-22 --dry-run
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync backfill --since 2026-06-22
```

Each prints one line per weigh-in and ends with a summary such as
`Fetched 162 from Withings: uploaded 0, skipped 162, failed 0. Exit code 0.` Weigh-ins that
Garmin already has are skipped, so this is safe to repeat. For a long history, import a
month at a time with `--since` and `--until` (for example
`--since 2026-06-22 --until 2026-07-31`); it is gentler on Garmin.

**9. Spot-check.** Open Garmin Connect and look at three or four dates. The day, the time
of day and the numbers should match the Withings app.

**10. Stop the toolbox and resume the schedule.**

```sh
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=0
kubectl -n withings-scale-sync patch cronjob withings-scale-sync -p "spec: {suspend: false}"
```

**11. Switch on the alerts** ([Alerts](#alerts)). Without them, a problem is only noticed
when weigh-ins stop appearing in Garmin.

## Part 3: Checking that it works

### The quick look

```sh
kubectl -n withings-scale-sync get cronjob,jobs
```

- The `cronjob` line shows `SUSPEND False` and a `LAST SCHEDULE` under an hour ago.
- The newest `job` lines show `Complete`. `Failed` means that run ended with a problem.

### Reading `status`

`status` is the fullest answer to "is it working?". It reads the data volume, so it needs
the toolbox:

```sh
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=1
kubectl -n withings-scale-sync rollout status deployment withings-scale-sync-toolbox
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync status
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=0
```

`status` changes nothing, so the schedule can stay on while you look. Stop the toolbox
afterwards.

```text
withings-scale-sync 0.1.0
Data directory:  /data

Last run:        2026-12-22 09:17 EST (43 minutes ago)
Last success:    2026-12-22 09:17 EST (43 minutes ago)
Fetch cursor:    2026-12-22 07:21 EST (3 hours ago)

Weigh-ins:       180 synced, 2 skipped, 1 failed

Failed weigh-ins:
  5551234567  2026-12-20 07:15  77.00kg (169.8lb)  (attempt 2 of 10; retried on the next run)
      GarminUnavailableError: Garmin Connect returned HTTP 503

Withings:        authorized. Access token valid until 2026-12-22 12:17 EST (in 2 hours); it is renewed automatically.
Garmin:          session saved. Access token valid until 2026-12-22 10:02 EST (in 2 minutes); it is renewed automatically. Garmin does not say when the sign-in itself expires.
```

| Line | What it tells you | When to worry |
| --- | --- | --- |
| Last run | When the program last ran, successful or not. | More than about an hour ago: the schedule is suspended or the cluster is not starting it. |
| Last success | When a run last finished with exit code `0`. | It differs from "Last run": the latest runs are failing. `<< STALE` appears after 48 hours without a success. |
| Fetch cursor | The time of the newest change the program has seen at Withings. It is roughly when you last weighed in, not when the program last ran. | Never, by itself. It only moves when there is a new weigh-in. |
| Weigh-ins: synced | Uploaded to Garmin, in total. | |
| Weigh-ins: skipped | Deliberately not uploaded: Garmin already had it, or the reading was implausible. Normal. | A number that grows with every weigh-in: readings are being rejected. The job log says why. |
| Weigh-ins: failed | Uploads that have not worked yet. Each is listed below with the reason. | A weigh-in marked `gave up after 10 attempts`: it stays failed until you [retry it](#a-weigh-in-is-stuck-as-failed). |
| Withings | Whether the Withings sign-in exists. | `not authorized` or `token file is unreadable`: [sign in again](#exit-code-20-sign-in-to-withings-again). |
| Garmin | Whether the Garmin sign-in exists. | `not signed in`: [sign in again](#exit-code-21-sign-in-to-garmin-again). |

"Access token valid until" is always a time within the next few hours, and may be in the
past for Garmin. That is normal: these short-lived tokens are renewed during a run. `status`
shows that a sign-in is stored, not that the service still accepts it; `doctor` tests that.

### Reading a run's log

```sh
kubectl -n withings-scale-sync get jobs                 # newest at the bottom
kubectl -n withings-scale-sync logs job/<job name>
```

Each line is one event. The ones worth knowing:

| Event | Meaning |
| --- | --- |
| `run.start` | The run began. Shows the version and settings (never secrets). |
| `withings.fetch.done` | How many weigh-ins Withings returned. |
| `weighin.uploaded` | One weigh-in went to Garmin, with its time and weight. |
| `weighin.skipped` | One weigh-in was not uploaded, with the `reason`. |
| `weighin.failed` | One upload failed, with the error. It is tried again next run. |
| `run.stale` | A warning: no successful run for more than 48 hours. |
| `run.end` | The run finished. **`exit_code` on this line is the result.** |

Job logs are kept for about a day, for the last three successful and five failed runs.

## Part 4: When an alert fires

### Find the exit code

```sh
kubectl -n withings-scale-sync get jobs
kubectl -n withings-scale-sync logs job/<newest failed job> --tail=3
```

The last line is `run.end` and contains `"exit_code"`. If there are no jobs at all in the
last hours, see [Nothing is running](#nothing-is-running).

### Exit codes

| Code | Meaning | What to do |
| --- | --- | --- |
| `0` | Success. Includes "nothing new". | Nothing. |
| `1` | Unexpected error. | Read the log. If it mentions Garmin, see [Garmin changed something](#exit-code-1-or-garmin-errors-that-do-not-go-away). |
| `2` | A setting is missing or invalid. The message names it. | [Fix the setting](#exit-code-2-a-setting-is-wrong). |
| `10` | Some weigh-ins uploaded, some failed. | Nothing if it happens once: they are retried. If it repeats, [look at `status`](#exit-code-10-keeps-coming-back). |
| `20` | Withings no longer accepts the sign-in. | [Sign in to Withings again](#exit-code-20-sign-in-to-withings-again). |
| `21` | Garmin no longer accepts the sign-in, or upload consent is missing. | [Sign in to Garmin again](#exit-code-21-sign-in-to-garmin-again). |
| `30` | Withings could not be reached. | Nothing: the next run tries again. If it lasts a day, check <https://status.withings.com>. |
| `31` | Garmin could not be reached, or is limiting requests. | Nothing: the next run tries again. Nothing is lost meanwhile. |

Nothing is lost while runs are failing. Weigh-ins stay at Withings, and the first successful
run uploads everything that was missed, with the original times.

### The sign-in procedure

Both sign-in fixes use the same frame. Do the steps in this order:

```sh
# 1. Pause the schedule
kubectl -n withings-scale-sync patch cronjob withings-scale-sync -p "spec: {suspend: true}"
# 2. Start the toolbox
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=1
kubectl -n withings-scale-sync rollout status deployment withings-scale-sync-toolbox

# 3. ... the sign-in command for the service that failed (below) ...

# 4. Check
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync doctor
# 5. Stop the toolbox and resume the schedule
kubectl -n withings-scale-sync scale deployment withings-scale-sync-toolbox --replicas=0
kubectl -n withings-scale-sync patch cronjob withings-scale-sync -p "spec: {suspend: false}"
```

Do not forget step 5. A schedule left suspended is the most likely way for the service to
stop silently; the alert rule catches it after three hours.

If a command answers `Another withings-scale-sync process is using the data directory`, a
run is still going. Wait a minute and try again.

### Exit code 20: sign in to Withings again

Follow [the sign-in procedure](#the-sign-in-procedure) with this as step 3, then do what
[Part 2, step 5](#part-2-first-deployment) describes:

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync auth withings
```

This is rare. It happens if access was revoked in the Withings account, the Withings
password changed, or the service did not run for a year.

### Exit code 21: sign in to Garmin again

Follow [the sign-in procedure](#the-sign-in-procedure) with this as step 3, then do what
[Part 2, step 6](#part-2-first-deployment) describes:

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync auth garmin
```

Expect this from time to time. Garmin ends sign-ins on its own schedule and does not say
when. The program contacts Garmin only when there is a weigh-in to upload, so an expired
Garmin sign-in is reported at the first weigh-in after it expired.

If Garmin answers that there were too many sign-in attempts, stop and wait an hour before
trying again. Repeated attempts make the block longer.

### Exit code 1, or Garmin errors that do not go away

Garmin has no official interface for this; the program uses the community library
`garminconnect`, and Garmin sometimes changes its side without notice. The sign is exit code
`1`, or `31` that lasts more than a day while Garmin Connect works normally in the app.

1. Run `doctor` in the toolbox ([procedure](#the-sign-in-procedure), without step 3). The
   failing line narrows it down.
2. If the Garmin lines fail and signing in again does not help, the library needs updating.
   This is a developer task: [Updating the Garmin library](#updating-the-garmin-library).

For exit code `1` with no mention of Garmin, keep the log of the failed job and open an
issue in the repository. Never paste the contents of the data volume into an issue.

### Exit code 2: a setting is wrong

The log's last lines name the setting.

- `WITHINGS_CLIENT_ID` or `WITHINGS_CLIENT_SECRET`: the secret did not arrive from Infisical.
  Check it:

  ```sh
  kubectl -n withings-scale-sync get externalsecret
  ```

  `STATUS` should be `SecretSynced`. If not, the Infisical secret `withings-scale-sync`
  (Global, path `/`) is missing, misnamed, or is not the JSON shown in
  [1.2](#12-put-the-client-id-and-secret-in-infisical). After fixing it in Infisical, wait up
  to 15 minutes; the next run picks it up.
- Any other name: it is in `kubernetes/base/configmap.yaml`. Correct it there and deploy
  again ([Deploying a new version](#deploying-a-new-version)).

### Exit code 10 keeps coming back

Look at the `Failed weigh-ins` list in [`status`](#reading-status). Each entry shows the
error from its last attempt.

- The same one or two weigh-ins fail every hour with the same error while newer ones upload:
  the problem is with those readings. They stop being tried after 10 attempts, and the runs
  go back to exit code `0`.
- Everything fails: treat it as
  [a Garmin problem](#exit-code-1-or-garmin-errors-that-do-not-go-away).

### A weigh-in is stuck as failed

A weigh-in that failed 10 times is left alone and shown as `gave up after 10 attempts`. To
have it tried again, in the toolbox, with the number from the start of its line in `status`:

```sh
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync retry 5551234567
kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync retry --all-failed
```

The first resets one weigh-in, the second all of them. The next run uploads them.

### Nothing is running

```sh
kubectl -n withings-scale-sync get cronjob
```

- `SUSPEND True`: it was left paused. Resume it:

  ```sh
  kubectl -n withings-scale-sync patch cronjob withings-scale-sync -p "spec: {suspend: false}"
  ```

- `SUSPEND False` but no recent `LAST SCHEDULE`, or jobs that never finish: look at the
  newest pod.

  ```sh
  kubectl -n withings-scale-sync get pods
  kubectl -n withings-scale-sync describe pod <pod name>
  ```

  The `Events` at the bottom say why it is not starting. The usual reasons are the node that
  holds the data volume being down (the pod waits for it), or the image not being
  pullable.

### The toolbox does not start

```sh
kubectl -n withings-scale-sync get pods
kubectl -n withings-scale-sync describe pod <toolbox pod name>
```

- `secret "withings-scale-sync-secrets" not found`: the Infisical secret is missing. See
  [Exit code 2](#exit-code-2-a-setting-is-wrong).
- `Pending` for more than a minute: the node holding the data volume is unavailable.

### A weigh-in is missing or wrong in Garmin

- **Missing, less than two hours old:** wait. The run is hourly and the scale itself can
  take a while to send a reading to Withings.
- **Missing, older:** check that it is in the Withings app. If it is, look for its day in the
  job logs: `weighin.skipped` gives the reason. Readings outside 30–300 kg are skipped as
  implausible.
- **Deleted in Garmin by hand:** it is not uploaded again; the ledger records it as done.
- **Wrong time of day:** times use the `TZ` setting, `America/New_York`. Weigh-ins made while
  travelling show the time it was at home.
- **Muscle mass looks high:** Garmin labels the figure "Skeletal Muscle Mass", but Withings
  measures total muscle mass. The number is the one the Withings app shows.

## Part 5: Routine jobs

### Running a sync now

Without waiting for 17 minutes past:

```sh
kubectl -n withings-scale-sync create job --from=cronjob/withings-scale-sync manual-1
kubectl -n withings-scale-sync logs -f job/manual-1
```

Use a new name each time (`manual-2`, ...). Jobs remove themselves after a day.

### Deploying a new version

A new version exists once a `develop` → `main` pull request has been merged; it appears at
<https://github.com/LegoHunter/withings-garmin-sync/releases> with its digest.

```powershell
git pull
kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin -Diff
kubernetes\deploy.ps1 sha256:<digest> -Context lcms-admin
```

There is nothing to stop first. A run that is in progress finishes on the old version and
the next one uses the new version. Sign-ins and the ledger are kept. A suspended schedule
stays suspended.

To go back, deploy the previous release's digest the same way.

### Updating the Garmin library

A developer task, for when Garmin has changed something
([above](#exit-code-1-or-garmin-errors-that-do-not-go-away)).

1. On a `feature/` branch: `uv lock --upgrade-package garminconnect`, then run the checks
   under [Development](#development).
2. Read the library's changes for the calls the program uses: `add_body_composition`,
   `get_daily_weigh_ins`, sign-in and token storage. They are wrapped in
   `src/withings_scale_sync/garmin/garminconnect_adapter.py`, the only file that touches the
   library.
3. Merge to `develop`, then to `main`, and deploy the new release.
4. Run `doctor` in the toolbox.

The version in a running image is in its label
`io.legohunter.withings-scale-sync.garminconnect-version`.

### Alerts

There are two independent ways to be told about a problem. Use at least the first.

**Prometheus and Pushover (the cluster's own alerting).** `kubernetes/monitoring/prometheus-rules.yaml`
holds two rules: no successful run for three hours, and a schedule that has never had a
successful run. They are not applied from this repository. Copy the rule group into
`lego-server-configuration/prometheus/prometheus-alerting-values.yaml` and apply it as that
repository's README describes. They cover every failure, including a schedule left
suspended.

**Health-check pings (optional).** A service such as healthchecks.io expects a signal every
hour and alerts when none arrives, which also covers the whole cluster being down.

1. Create a check there with a period of 1 hour and a grace time of 2 hours. Copy its ping
   URL.
2. Add it to the Infisical secret as a third value:

   ```json
   {"client_id": "...", "client_secret": "...", "healthcheck_url": "https://hc-ping.com/<uuid>"}
   ```

3. `kubectl apply -f kubernetes/optional/healthcheck-external-secret.yaml`

Each scheduled run then reports success, or failure with its exit code. To switch it off,
delete that ExternalSecret and the Secret `withings-scale-sync-healthcheck`.

### The data volume

The data volume is on one cluster node (storage class `local-path`) and is not backed up.
That is deliberate: it holds nothing that cannot be recreated.

If it is lost, deploy again and do [Part 2](#part-2-first-deployment) from step 3. In step 8
the backfill finds the weigh-ins already in Garmin and skips them.

It contains the two sign-ins, which give access to your Withings and Garmin accounts. Do
not copy its files anywhere, and do not paste them into a ticket or a chat.

### Removing the service

Deleting the namespace removes everything, including the data volume and both sign-ins.
Weigh-ins already in Garmin stay there.

```sh
kubectl delete namespace withings-scale-sync
```

Then delete the Infisical secret, and revoke the application's access in the Withings
account settings.

## Reference

### Commands

Run in the toolbox as
`kubectl -n withings-scale-sync exec -it deployment/withings-scale-sync-toolbox -- withings-scale-sync <command>`.

| Command | What it does | Changes anything? |
| --- | --- | --- |
| `status` | Shows the last run, totals, failed weigh-ins and sign-ins. | No |
| `doctor` | Tests the settings, the data volume and both sign-ins against the real services. | Renews the Withings token, as a run does |
| `auth withings` | Signs in to Withings. | Replaces the Withings sign-in |
| `auth garmin` | Signs in to Garmin. | Replaces the Garmin sign-in |
| `run` | One sync. This is what the schedule runs. | Uploads new weigh-ins |
| `run --dry-run` | Shows what a sync would upload. | No |
| `backfill --since YYYY-MM-DD [--until YYYY-MM-DD]` | Imports a date range, slowly. Safe to repeat. | Uploads missing weigh-ins |
| `backfill ... --dry-run` | Shows what the import would upload. | No |
| `retry <number>` / `retry --all-failed` | Makes failed weigh-ins eligible again. | Resets their attempt count |
| `--version` | Prints the version. | No |

### Settings

Set in `kubernetes/base/configmap.yaml`, except the two marked "Infisical". Changing one
means editing the file and deploying again.

| Setting | Default | Meaning |
| --- | --- | --- |
| `WITHINGS_CLIENT_ID`, `WITHINGS_CLIENT_SECRET` | required (Infisical) | The Withings application. |
| `HEALTHCHECK_URL` | unset (Infisical, optional) | Health-check ping URL. |
| `WITHINGS_REDIRECT_URI` | `http://localhost:8765/callback` | Must equal the application's callback URL. |
| `TZ` | `America/New_York` | Time zone for the times sent to Garmin and shown in output. |
| `SYNC_START_DATE` | 7 days ago | Earliest day fetched by the first run on an empty data volume. |
| `HEIGHT_M` | unset | Height in metres. When set, BMI is sent to Garmin. |
| `SYNC_BODY_COMPOSITION` | `true` | `false` sends weight only. |
| `SYNC_MANUAL_ENTRIES` | `true` | Include weights typed into the Withings app. |
| `GARMIN_DEDUP_CHECK` | `true` | Ask Garmin whether it already has a weigh-in before uploading. |
| `WEIGHT_MIN_KG`, `WEIGHT_MAX_KG` | `30`, `300` | Readings outside this range are skipped. |
| `FAT_MIN_PCT`, `FAT_MAX_PCT` | `2`, `70` | Body-fat readings outside this range are left out. |
| `LOOKBACK_OVERLAP_HOURS` | `24` | How far back each run looks again, to catch late readings. |
| `MAX_ATTEMPTS` | `10` | Attempts before a failing weigh-in is left alone. |
| `LOG_LEVEL` | `INFO` | |
| `LOG_FORMAT` | `json` | The toolbox uses `text`. |
| `DATA_DIR` | `/data` | Where the data volume is mounted. |
| `GARMIN_EMAIL`, `GARMIN_PASSWORD` | unset | Automatic Garmin sign-in. Not used: it would store the password and cannot answer a verification code. |

### What is in the cluster

Everything is in the namespace `withings-scale-sync`, defined under `kubernetes/` and
assembled with Kustomize.

| File | What it creates |
| --- | --- |
| `base/namespace.yaml` | The namespace, with Pod Security "restricted" enforced |
| `base/external-secret.yaml` | `ExternalSecret` that produces the Secret `withings-scale-sync-secrets` from Infisical |
| `base/configmap.yaml` | The non-secret settings |
| `base/pvc.yaml` | The 256Mi data volume `withings-scale-sync-data` (storage class `local-path`) |
| `base/cronjob.yaml` | The hourly sync, at 17 minutes past |
| `base/toolbox.yaml` | The toolbox: a Deployment with no replicas |
| `base/networkpolicy.yaml` | Outbound DNS and HTTPS only; nothing inbound |
| `optional/healthcheck-external-secret.yaml` | Health-check pings; applied separately |
| `monitoring/prometheus-rules.yaml` | Alert rules to copy into `lego-server-configuration`; not applied from here |

`kubernetes/deploy.sh` (Bash) and `kubernetes/deploy.ps1` (PowerShell) apply them with the
image pinned by digest. They do the same thing:

```sh
kubernetes/deploy.sh sha256:<digest> --render   # print the manifests, contact no cluster
kubernetes/deploy.sh sha256:<digest> --diff     # show what would change
kubernetes/deploy.sh sha256:<digest>            # apply
```

```powershell
kubernetes\deploy.ps1 sha256:<digest> -Render
kubernetes\deploy.ps1 sha256:<digest> -Diff
kubernetes\deploy.ps1 sha256:<digest>
```

Both use kubectl's current context unless another is named: `KUBECTL_CONTEXT=<name>` before
the Bash command, `-Context <name>` after the PowerShell one. Applying needs an
administrator context. Applying again is safe.

No Secret manifest exists in this repository. The Withings Client ID and Secret come from
Infisical through External Secrets Operator. The Withings tokens and the Garmin session are
not in Infisical: they change as the service runs, so they live on the data volume.

### Build and release pipeline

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

### Container image

`kubernetes/Containerfile` builds the image the CronJob runs. To build and check it locally
(podman, or docker with `CONTAINER_TOOL=docker`):

```sh
podman build -f kubernetes/Containerfile -t withings-garmin-sync .
kubernetes/smoke-test.sh withings-garmin-sync
```

The smoke test runs the image the way the cluster will: as user `10001:10001`, with a
read-only root filesystem and only `/tmp` and `/data` writable.

The image's labels record the commit (`org.opencontainers.image.revision`) and the
`garminconnect` version (`io.legohunter.withings-scale-sync.garminconnect-version`).

### Development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 if it is missing.

```sh
uv sync                      # create .venv from uv.lock
uv run withings-scale-sync --version
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest
```

The tests make no network calls.

### Running on a workstation

The program also runs outside the cluster, on Linux, macOS or Windows, with its own data
folder. Set the settings as environment variables first (PowerShell shown):

```powershell
$env:WITHINGS_CLIENT_ID = "<Client ID>"
$env:WITHINGS_CLIENT_SECRET = "<Client Secret>"
$env:DATA_DIR = "D:\some\private\folder"
$env:LOG_FORMAT = "text"
uv run withings-scale-sync doctor
```

A workstation and the cluster each have their own sign-ins and ledger. Running both against
the same accounts is safe, since each finds the other's uploads in Garmin, but there is no
reason to keep both going.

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

Verified against a live account in December 2026: authorization, token refresh and
`getmeas` with both kinds of window. Not yet seen live: the exact status Withings returns for
an expired authorization code or a revoked refresh token, and whether guest weigh-ins are
excluded under `category=1` (§6.1).

### Garmin

Checked by reading the installed `garminconnect` 0.3.22 source, then against a live Garmin
account, December 2026: sign-in with a verification code, upload consent, uploads (time of
day, weight, body fat, muscle mass, bone mass and water all arrived as sent) and reading
weigh-ins back. Not yet seen live: an expired Garmin sign-in (exit 21).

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
  shape; a live read-back confirmed it. Garmin stores weight rounded to 0.01 kg, which is
  inside the 0.05 kg tolerance of the duplicate check.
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

### Runbook

- **§15 is Parts 1, 2 and 4 of this page**, with the Client ID and Secret going into Infisical
  (not `deploy/secret.yaml`), the toolbox started with `kubectl scale` (not
  `kubectl apply -f deploy/toolbox-pod.yaml`), and the image chosen by digest from a GitHub
  Release.
- **The schedule is suspended before the first run**, straight after deploying, so the
  expected exit code 20 on an empty data volume does not happen.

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
