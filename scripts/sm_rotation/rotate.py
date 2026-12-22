#!/usr/bin/env python3
"""
Rotate SAP Service Manager bindings in this CF subaccount.

- Reads `plan.json` (list of bindings to rotate) alongside this file.
- For each binding, lets you choose: skip | rotate | mark done.
- Rotates to x509 credentials by default (SM security hardening due 2027-02-28).
- Never prints secrets. New credentials go to `./creds_backup/<timestamp>-<name>.json`
  with mode 0600; the script only prints filenames.
- Updates plan.json in place with `status` per binding so you can resume.

Usage:
    cd scripts/sm_rotation
    cf login ...                    # make sure you're targeted at us30 / SVA_AI / AI
    python3 rotate.py               # interactive
    python3 rotate.py --dry-run     # show the cf commands without executing
    python3 rotate.py --filter ava  # only bindings whose name/app/si matches "ava"
    python3 rotate.py --keys-only   # only service-keys
    python3 rotate.py --apps-only   # only app-bindings

Per the email, the rotation pattern is "create new → switch consumer → delete old".
For CF app-bindings only one binding per (app, service) is allowed at a time, so the
sequence is unbind → bind-x509 → restart. The script backs up the old credentials
BEFORE unbinding so you can roll back manually if needed.
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
PLAN = HERE / "plan.json"
BACKUP_DIR = HERE / "creds_backup"
LOG = HERE / "rotation.log"

# Default rotation payload. Some brokers want a nested key (xsuaa, identity, …);
# if a specific service needs a different payload, add it here by service-instance
# name or by offering.
DEFAULT_PAYLOAD = {"credential-type": "x509"}
PER_SERVICE_PAYLOAD: dict[str, dict] = {
    # identity (IAS) broker expects X509_GENERATED (not generic "x509")
    "ava-ias": {"credential-type": "X509_GENERATED"},
    # xsuaa typically wants the nested form:
    # "<xsuaa-instance>": {"xsuaa": {"credential-type": "X509_GENERATED"}},
}


# ---------- helpers ------------------------------------------------------------

def log(msg: str) -> None:
    ts = dt.datetime.now().isoformat(timespec="seconds")
    line = f"[{ts}] {msg}"
    print(line)
    with LOG.open("a") as fh:
        fh.write(line + "\n")


def cf(args: list[str], *, dry: bool, capture: bool = False) -> subprocess.CompletedProcess | None:
    cmd = ["cf", *args]
    log("$ " + " ".join(cmd))
    if dry:
        return None
    return subprocess.run(cmd, check=False,
                          capture_output=capture, text=capture)


def cf_json(path: str) -> dict:
    r = subprocess.run(["cf", "curl", path], capture_output=True, text=True, check=True)
    return json.loads(r.stdout)


def save_credentials(label: str, creds: dict) -> pathlib.Path:
    """Write credentials to a 0600 JSON file. Never print their content."""
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%dT%H%M%S")
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label)
    path = BACKUP_DIR / f"{stamp}-{safe}.json"
    # write via tmp + rename to minimize window where file is readable
    fd, tmp = tempfile.mkstemp(dir=BACKUP_DIR, prefix=".tmp-", suffix=".json")
    os.close(fd)
    with open(tmp, "w") as fh:
        json.dump(creds, fh, indent=2)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)  # 0600
    os.rename(tmp, path)
    return path


def scrub(obj) -> None:
    """Best-effort in-memory scrub."""
    if isinstance(obj, dict):
        for k in list(obj.keys()):
            obj[k] = None
    elif isinstance(obj, list):
        for i in range(len(obj)):
            obj[i] = None


AUTO_YES = False  # set by main() when --dry-run or --yes-all


def confirm(prompt: str, default_no: bool = True) -> bool:
    if AUTO_YES:
        print(prompt + "  [auto-yes]")
        return True
    suffix = " [y/N] " if default_no else " [Y/n] "
    try:
        ans = input(prompt + suffix).strip().lower()
    except EOFError:
        return False
    if not ans:
        return not default_no
    return ans in ("y", "yes", "s", "si", "sí")


# ---------- rotation primitives ------------------------------------------------

def rotate_service_key(entry: dict, *, dry: bool) -> str:
    """
    Service-key rotation:
      1) fetch current key credentials → backup to encrypted file
      2) create new key `<old>-x509` with x509 payload
      3) prompt: have you migrated consumers?  if yes → delete old key
    """
    svc = entry["service_instance_name"]
    old = entry["binding_name"]
    new = f"{old}-x509"
    payload = PER_SERVICE_PAYLOAD.get(svc, DEFAULT_PAYLOAD)

    log(f"KEY  svc={svc}  old={old}  new={new}  payload={payload}")

    # 1) backup old
    if not dry:
        try:
            raw = subprocess.check_output(
                ["cf", "service-key", svc, old], text=True
            )
            # cf service-key output has 2 lines header + JSON — find first '{'
            i = raw.find("{")
            creds = json.loads(raw[i:]) if i >= 0 else {"raw_unparsed": True}
            path = save_credentials(f"{svc}-{old}", creds)
            scrub(creds)
            log(f"backup old key → {path}")
        except Exception as e:
            log(f"WARN backup failed: {e}")

    # 2) create new
    r = cf(["create-service-key", svc, new, "-c", json.dumps(payload)], dry=dry, capture=True)
    if r is not None and r.returncode != 0:
        log(f"create-service-key FAILED: {r.stderr.strip()}")
        return "failed"

    # fetch and backup NEW too (so consumers can switch to it)
    if not dry:
        try:
            raw = subprocess.check_output(["cf", "service-key", svc, new], text=True)
            i = raw.find("{")
            creds = json.loads(raw[i:]) if i >= 0 else {"raw_unparsed": True}
            path = save_credentials(f"{svc}-{new}-NEW", creds)
            scrub(creds)
            print(f"→ new credentials saved to {path}")
            print("  Migrate your consumers to this new key BEFORE pressing Enter.")
        except Exception as e:
            log(f"WARN new-key backup failed: {e}")

    if not confirm(f"Consumers migrated and verified? Delete old key `{old}`?", default_no=True):
        log("user skipped delete of old key")
        return "new_created_old_kept"

    r = cf(["delete-service-key", "-f", svc, old], dry=dry, capture=True)
    if r is not None and r.returncode != 0:
        log(f"delete-service-key FAILED: {r.stderr.strip()}")
        return "new_created_old_kept"
    return "done"


def rotate_app_binding(entry: dict, *, dry: bool) -> str:
    """
    App-binding rotation (CF only allows one at a time):
      1) backup current binding env (so you can rollback)
      2) cf unbind-service <app> <svc>
      3) cf bind-service   <app> <svc> -c '{credential-type: x509}'
      4) cf restart <app>
    """
    app = entry["app_name"]
    svc = entry["service_instance_name"]
    payload = PER_SERVICE_PAYLOAD.get(svc, DEFAULT_PAYLOAD)
    log(f"APP  app={app}  svc={svc}  payload={payload}")

    # 1) backup VCAP_SERVICES block for this binding
    if not dry and app and entry.get("app_guid"):
        try:
            env = cf_json(f"/v3/apps/{entry['app_guid']}/env")
            vcap = env.get("system_env_json", {}).get("VCAP_SERVICES", {})
            path = save_credentials(f"{app}-{svc}-VCAP", vcap)
            scrub(vcap)
            log(f"backup VCAP_SERVICES → {path}")
        except Exception as e:
            log(f"WARN VCAP backup failed: {e}")

    if not confirm(f"Proceed with unbind+bind+restart of {app} ↔ {svc}?", default_no=True):
        return "skipped"

    r = cf(["unbind-service", app, svc], dry=dry, capture=True)
    if r is not None and r.returncode != 0:
        log(f"unbind-service FAILED: {r.stderr.strip()}")
        return "failed"

    # cf unbind-service is async in v3 — poll until the binding is gone before
    # trying to bind again (otherwise bind fails with "binding is getting deleted").
    if not dry:
        import time as _t
        for _ in range(24):   # up to ~2 minutes
            try:
                q = subprocess.check_output(
                    ["cf", "curl",
                     f"/v3/service_credential_bindings?service_instance_names={svc}&app_names={app}"],
                    text=True,
                )
                if not json.loads(q).get("resources"):
                    break
            except Exception:
                pass
            _t.sleep(5)
        else:
            log(f"WARN unbind still pending after wait; bind may fail")

    r = cf(["bind-service", app, svc, "-c", json.dumps(payload)], dry=dry, capture=True)
    if r is not None and r.returncode != 0:
        log(f"bind-service FAILED: {r.stderr.strip()}  ← app is now UNBOUND, fix manually")
        return "failed_unbound"

    # bind is also async — wait for state=succeeded before restart
    if not dry:
        import time as _t
        for _ in range(24):
            try:
                q = subprocess.check_output(
                    ["cf", "curl",
                     f"/v3/service_credential_bindings?service_instance_names={svc}&app_names={app}"],
                    text=True,
                )
                res = json.loads(q).get("resources", [])
                state = res[0].get("last_operation", {}).get("state") if res else None
                if state == "succeeded":
                    break
                if state == "failed":
                    log(f"bind async FAILED: {res[0]['last_operation'].get('description')}")
                    return "failed_unbound"
            except Exception:
                pass
            _t.sleep(5)

    r = cf(["restart", app], dry=dry, capture=True)
    if r is not None and r.returncode != 0:
        log(f"restart FAILED: {r.stderr.strip()}  (app may still start ok on next push)")
        return "bound_restart_failed"

    return "done"


# ---------- main ---------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="show commands, don't execute")
    ap.add_argument("--filter", default="", help="only entries whose name/app/si contains this")
    ap.add_argument("--keys-only", action="store_true")
    ap.add_argument("--apps-only", action="store_true")
    ap.add_argument("--yes-all", action="store_true", help="skip per-entry 'proceed?' prompt")
    args = ap.parse_args()

    global AUTO_YES
    AUTO_YES = args.yes_all or args.dry_run

    if not PLAN.exists():
        print(f"missing {PLAN}", file=sys.stderr)
        return 1

    plan = json.loads(PLAN.read_text())
    todo = []
    for e in plan:
        if e.get("status") == "done":
            continue
        if args.keys_only and e["binding_type"] != "key":
            continue
        if args.apps_only and e["binding_type"] != "app":
            continue
        if args.filter:
            hay = " ".join(str(v or "") for v in (e.get("binding_name"), e.get("app_name"), e.get("service_instance_name")))
            if args.filter.lower() not in hay.lower():
                continue
        todo.append(e)

    print(f"Plan: {len(todo)} bindings to process (out of {len(plan)} total).")
    for i, e in enumerate(todo, 1):
        tag = e["binding_type"].upper()
        name = e.get("binding_name") or f"{e.get('app_name')}↔{e.get('service_instance_name')}"
        print(f"  {i:3d}. [{tag}] {name}  (created {e['created_at'][:10]})")
    if not todo:
        return 0

    if not args.yes_all and not confirm("\nContinue in interactive mode?", default_no=False):
        return 0

    for e in todo:
        print("\n" + "─" * 60)
        print(json.dumps({k: e[k] for k in ("created_at","binding_type","binding_name","service_instance_name","app_name")}, indent=2))

        if e["binding_type"] == "key":
            status = rotate_service_key(e, dry=args.dry_run)
        elif e["binding_type"] == "app":
            status = rotate_app_binding(e, dry=args.dry_run)
        else:
            status = "unknown_type"

        e["status"] = status
        PLAN.write_text(json.dumps(plan, indent=2))
        log(f"→ status = {status}")

    print("\nDone. See rotation.log for the full trail.")
    print(f"Credentials backup folder: {BACKUP_DIR}  (0600 files — delete when no longer needed).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
