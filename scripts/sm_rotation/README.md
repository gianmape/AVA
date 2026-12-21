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

- **x509 certs expire in 30 days.** Schedule a rotation job for all x509 bindings well before day 30.
- When all 39 are `status: done`, **wipe `creds_backup/`** (`rm -rf creds_backup/`). Those files are 0600 but still shouldn't live on your laptop longer than the rollback window.
- For the one non-default plan entitlement (`global-offerings-audit`): decide to keep (renew approval before 28 Feb) or drop (no action — SAP removes entitlement after that date).

## Rollback

If an app doesn't come back after rebinding to x509, the backup under `creds_backup/<timestamp>-<app>-<svc>-VCAP.json` has the old `VCAP_SERVICES` entry. Recreate the binding manually with the old credential type:

```bash
cf unbind-service <app> <svc>
cf bind-service   <app> <svc>     # no -c → default (secret)
cf restart        <app>
```

…then open a ticket with the broker owner about x509 support before trying again.
