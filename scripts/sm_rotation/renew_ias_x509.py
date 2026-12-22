#!/usr/bin/env python3
"""
Renew x509 IAS bindings before they expire.

x509 bindings issued by SAP IAS carry a 30-day certificate. This script
checks every app bound to a given IAS instance, and when any certificate
is within THRESHOLD days of expiry it rebinds the app with a fresh x509
credential and restarts it.

Default scope: apps bound to `ava-ias` in the currently-targeted CF
space (SAP CS&D - SVA_AI / AI). Pass --instance / --threshold-days / --apps
to narrow or widen that.

Usage:
    cd scripts/sm_rotation
    cf login ...
    python3 renew_ias_x509.py                  # dry-run report (default)
    python3 renew_ias_x509.py --apply          # actually rotate what's due
    python3 renew_ias_x509.py --apply --force  # rotate even if not near expiry

Exit codes:
    0 nothing to rotate (or --apply succeeded)
    1 renewal needed but --apply was not passed (good for cron checks)
    2 something failed during rotation (caller should alarm)
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import subprocess
import sys
import time


DEFAULT_INSTANCE = "ava-ias"
DEFAULT_THRESHOLD_DAYS = 10
DEFAULT_PAYLOAD = {"credential-type": "X509_GENERATED"}


def cf_json(path: str) -> dict:
    r = subprocess.run(["cf", "curl", path], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


def resolve_instance_guid(name: str) -> str | None:
    d = cf_json(f"/v3/service_instances?names={name}")
    r = d.get("resources", [])
    return r[0]["guid"] if r else None


def list_app_bindings(instance_guid: str) -> list[dict]:
    d = cf_json(f"/v3/service_credential_bindings?service_instance_guids={instance_guid}&type=app&per_page=100")
    return d.get("resources", [])


def app_name(app_guid: str) -> str:
    try:
        return cf_json(f"/v3/apps/{app_guid}")["name"]
    except Exception:
        return app_guid[:8]


def cert_expiry(binding_guid: str) -> dt.datetime | None:
    """Fetch binding details and return cert expiry, or None if not x509."""
    try:
        d = cf_json(f"/v3/service_credential_bindings/{binding_guid}/details")
    except subprocess.CalledProcessError:
        return None
    creds = d.get("credentials", {})
    ts = creds.get("certificate_expires_at")
    if not ts:
        return None
    # ISO 8601 — Z suffix means UTC
    return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))


def wait_binding_gone(instance_name: str, app_name: str, timeout_s: int = 120) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        d = cf_json(f"/v3/service_credential_bindings?service_instance_names={instance_name}&app_names={app_name}")
        if not d.get("resources"):
            return True
        time.sleep(5)
    return False


def wait_binding_ready(instance_name: str, app_name: str, timeout_s: int = 120) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        d = cf_json(f"/v3/service_credential_bindings?service_instance_names={instance_name}&app_names={app_name}")
        r = d.get("resources", [])
        if r:
            state = r[0].get("last_operation", {}).get("state")
            if state in ("succeeded", "failed"):
                return state
        time.sleep(5)
    return "timeout"


def rotate(app: str, instance: str, payload: dict) -> str:
    def _run(cmd):
        return subprocess.run(cmd, capture_output=True, text=True)

    r = _run(["cf", "unbind-service", app, instance])
    if r.returncode != 0:
        return f"unbind failed: {r.stderr.strip()}"
    if not wait_binding_gone(instance, app):
        return "unbind timeout"

    r = _run(["cf", "bind-service", app, instance, "-c", json.dumps(payload)])
    if r.returncode != 0:
        return f"bind failed: {r.stderr.strip()}"
    state = wait_binding_ready(instance, app)
    if state != "succeeded":
        return f"bind async {state}"

    r = _run(["cf", "restart", app])
    if r.returncode != 0:
        return f"restart failed (binding is x509 but app may be unhealthy): {r.stderr.strip()}"
    return "ok"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--instance", default=DEFAULT_INSTANCE,
                    help=f"IAS service instance name (default: {DEFAULT_INSTANCE})")
    ap.add_argument("--threshold-days", type=int, default=DEFAULT_THRESHOLD_DAYS,
                    help=f"Rotate if cert expires within N days (default: {DEFAULT_THRESHOLD_DAYS})")
    ap.add_argument("--apps", nargs="*",
                    help="Limit to these app names (default: every app bound to the instance)")
    ap.add_argument("--apply", action="store_true",
                    help="Actually rotate — without this flag the script only reports")
    ap.add_argument("--force", action="store_true",
                    help="Rotate even when cert is not near expiry (requires --apply)")
    args = ap.parse_args()

    now = dt.datetime.now(dt.timezone.utc)
    threshold = dt.timedelta(days=args.threshold_days)

    guid = resolve_instance_guid(args.instance)
    if not guid:
        print(f"service instance {args.instance!r} not found in current CF target", file=sys.stderr)
        return 2
    print(f"Instance: {args.instance}  guid={guid[:8]}…  now={now.isoformat(timespec='seconds')}")

    bindings = list_app_bindings(guid)
    rows = []
    for b in bindings:
        app_rel = (b.get("relationships", {}).get("app") or {}).get("data")
        if not app_rel:
            continue
        app = app_name(app_rel["guid"])
        if args.apps and app not in args.apps:
            continue
        exp = cert_expiry(b["guid"])
        rows.append((app, exp))

    if not rows:
        print("No app-bindings found for this instance (with current filters).")
        return 0

    print(f"\n{'app':30}  {'cert expires':30}  {'in days':>8}  action")
    print(f"{'-'*30}  {'-'*30}  {'-'*8}  ------")
    needs = []
    for app, exp in sorted(rows):
        if exp is None:
            print(f"{app:30}  {'(no cert — binding-secret)':30}  {'n/a':>8}  n/a")
            continue
        delta = exp - now
        tag = "ROTATE" if (delta < threshold or args.force) else "ok"
        print(f"{app:30}  {exp.isoformat(timespec='seconds'):30}  {delta.days:>8}  {tag}")
        if tag == "ROTATE":
            needs.append(app)

    if not needs:
        print(f"\nAll certs comfortably above the {args.threshold_days}-day threshold. Nothing to do.")
        return 0

    if not args.apply:
        print(f"\n{len(needs)} binding(s) would be rotated. Re-run with --apply to proceed.")
        return 1

    print(f"\nRotating {len(needs)} binding(s)…")
    failed = 0
    for app in needs:
        print(f"  {app} ↔ {args.instance} …", end=" ", flush=True)
        status = rotate(app, args.instance, DEFAULT_PAYLOAD)
        print(status)
        if status != "ok":
            failed += 1

    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
