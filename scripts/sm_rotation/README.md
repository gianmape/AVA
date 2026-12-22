# SM Binding Rotation — SVA_AI subaccount (us30)

Rotate Service Manager bindings for SAP's 2027 security hardening.

## Context

From the email received 2026-12-21:
- **Action 1** — rotate all bindings created **before 2026-10-22** by **2026-12-31** (or they may be revoked).
- **Action 2** — all new bindings must use **x509** (not binding-secret) by **2027-02-28**.
- **Action 3** — renew approval for non-default SM plans by **2027-02-28** (not blocking for us; see below).

Inventory in this subaccount (as of 2026-12-21):
- 61 bindings total across ~15 apps.
- **39** are pre-2026-10-22 → **immediate rotation**.
- 22 are newer → should still migrate to x509 before Feb.

Entitlements in global account:
- Active: `subaccount-admin` ✅ default
- Entitled (unused): `service-operator-access`, `subaccount-audit`, `container` ✅ default
- Entitled (unused): `global-offerings-audit` ⚠️ NOT default — if we don't need it, let it expire; otherwise start renewal process.

## Prereqs

```bash
cf login -a https://api.cf.us30.hana.ondemand.com   # org SAP CS&D - SVA_AI, space AI
```

## Files

- `plan.json` — the 39 bindings to rotate, with status tracking per entry.
- `rotate.py` — interactive rotation driver.
- `creds_backup/` — created on first run. Holds the old & new credentials per binding as 0600 JSON files, so you can rollback or hand creds to consumers. **Delete after migration.**
- `rotation.log` — append-only trail of every cf command and its outcome.

## Usage

Start with a dry run to see what would happen:

```bash
cd scripts/sm_rotation
python3 rotate.py --dry-run
```

Rotate just `ava` + `ava-approuter` first (pilot):

```bash
python3 rotate.py --filter ava
```

Rotate the rest in groups (recommended: by consumer app so you can validate one subsystem at a time):

```bash
python3 rotate.py --filter pid-            # pid-dashboard, pid-ai-proxy, pid-admin
python3 rotate.py --filter sva-report-gen
python3 rotate.py --filter sourcing-
python3 rotate.py --filter gr-chase
python3 rotate.py --filter invoice-flow
python3 rotate.py --apps-only              # remaining app bindings
python3 rotate.py --keys-only              # legacy service-keys (catman, pdw, process-automation…)
```

Each entry prompts before unbind/bind/restart (for apps) or before deleting the old key (for keys), so you can:
1. See the new credentials path.
2. Migrate any consumer that depends on them (CI, pipeline, external callers).
3. Verify the app/consumer works.
4. Only then confirm deletion of the old binding.

`plan.json` is updated in place with `status` per entry (`done`, `skipped`, `failed`, …), so re-running picks up where you left off.

## Per-broker payload differences

Default payload is `{"credential-type": "x509"}`. Some brokers want a nested structure (xsuaa wants `{"xsuaa":{"credential-type":"X509_GENERATED"}}`, etc.). If `cf bind-service` rejects the payload, add an override in `rotate.py` → `PER_SERVICE_PAYLOAD`.

## Post-migration — don't forget

- **x509 certs expire in 30 days.** See **Periodic cert renewal** below.
- When all 39 are `status: done`, **wipe `creds_backup/`** (`rm -rf creds_backup/`). Those files are 0600 but still shouldn't live on your laptop longer than the rollback window.
- For the one non-default plan entitlement (`global-offerings-audit`): decide to keep (renew approval before 28 Feb) or drop (no action — SAP removes entitlement after that date).

## Periodic cert renewal

x509 bindings to IAS carry a 30-day certificate. For the ava subaccount we currently use the **manual-with-reminder** approach:

### Quick usage

```bash
cd scripts/sm_rotation
cf login -a https://api.cf.us30.hana.ondemand.com

python3 renew_ias_x509.py                  # dry-run report, exit 1 if renewal needed
python3 renew_ias_x509.py --apply          # rotate what's due
python3 renew_ias_x509.py --apply --force  # rotate everything regardless of expiry
python3 renew_ias_x509.py --threshold-days 15  # widen the "near expiry" window
python3 renew_ias_x509.py --instance some-other-ias  # different instance
```

The script:
1. Queries every app-binding on the target IAS instance via CF API.
2. Reads each binding's `certificate_expires_at`.
3. Prints a table showing cert expiry and days remaining per app.
4. If any cert is within `--threshold-days` (default 10), rotation is proposed.
5. With `--apply` it rebinds (unbind → wait → bind x509 → wait → restart) each app due for renewal.

Exit codes are cron-friendly: `0` nothing to do, `1` renewal needed but `--apply` not passed, `2` something failed.

### Calendar reminder

`ava-ias-rotation-reminder.ics` — a monthly recurring calendar event that fires on 2027-01-13 (7 days before the current cert expires) and every month after. Import it once into Calendar.app:

```bash
open ava-ias-rotation-reminder.ics
```

The event has two alarms: one 12 hours before, one at the event time. The description carries the exact commands to run.

### Replacing with automation later

If you outgrow the manual flow, the natural upgrades are:
- A GitHub Action on `schedule:` cron that runs `renew_ias_x509.py --apply` with CF credentials as GH Secrets.
- A SAP BTP Job Scheduler job that calls `renew_ias_x509.py` inside a CF task of the ava app.
- A `/internal/rotate-ias` endpoint on ava that any external scheduler can poke (needs auth guard).

Delete the calendar event once one of these is live.

## aicoresap — pending until broker adds x509

The AI Core service (plan `sap-internal`, instance `aicoresap`) currently uses `clientsecret` copied as `AICORE_CLIENT_SECRET` env var on the ava app. When the SM-wide x509 deadline (2027-02-28) was investigated, the broker (`sm-aicore-mlfproduction-*`) was found to **silently return binding-secret regardless of the `credential-type` payload** — so x509 migration is blocked at the broker level, not at ours.

Monitoring strategy until this changes:

```bash
python3 probe_aicore_x509.py             # exit 0 = still blocked, 10 = UNBLOCKED
python3 probe_aicore_x509.py --instance some-other-aicore
```

The probe creates a temporary service-key with `{"credential-type":"X509_GENERATED"}`, inspects whether the returned credentials contain `certificate` + `key`, and deletes the probe. Safe to run any time. `aicore-x509-probe-reminder.ics` is a monthly recurring event starting 2027-01-15 to nudge you to run it.

When the probe eventually returns `exit 10 (UNBLOCKED)`, the migration plan is:
1. Add a VCAP reader in `shared/config.py` that prefers `VCAP_SERVICES.aicore[0].credentials` when present and falls back to `AICORE_*` env vars.
2. `cf push ava` with the dual-mode reader (no behaviour change yet).
3. `cf bind-service ava aicoresap -c '{"credential-type":"X509_GENERATED"}'`, then `cf unset-env ava AICORE_CLIENT_SECRET`, then `cf restart ava`.
4. Verify logs show `AICORE_* source=VCAP(x509)` and an embedding request succeeds.
5. Delete the old service-key (`cf delete-service-key aicoresap SVA-20261218b`) and the obsolete env vars.
6. Add `aicoresap` to `renew_ias_x509.py` (or generalise it) so the 30-day rotation covers both.

## Rollback

If an app doesn't come back after rebinding to x509, the backup under `creds_backup/<timestamp>-<app>-<svc>-VCAP.json` has the old `VCAP_SERVICES` entry. Recreate the binding manually with the old credential type:

```bash
cf unbind-service <app> <svc>
cf bind-service   <app> <svc>     # no -c → default (secret)
cf restart        <app>
```

…then open a ticket with the broker owner about x509 support before trying again.
