#!/usr/bin/env python3
"""
Probe whether the AI Core broker (plan sap-internal) started supporting
x509 bindings. Today the broker silently returns binding-secret regardless
of the requested credential-type. The email from SAP (2026-12-21) sets
2027-02-28 as the deadline for x509 across all SM-managed plans, so the
broker is expected to gain x509 support before then.

This probe:
  1. creates a service-key on aicoresap with credential-type X509_GENERATED
  2. reads the key's credentials
  3. checks for the x509-shape fields (certificate, key, certurl)
  4. deletes the probe
  5. exits 0 and prints "still blocked" if x509 not supported,
     exits 10 and prints "UNBLOCKED!" if the broker now returns x509
     (so cron can alarm on that exit code).

Usage:
    cd scripts/sm_rotation
    cf login ...
    python3 probe_aicore_x509.py
    python3 probe_aicore_x509.py --instance some-other-aicore
"""
from __future__ import annotations
import argparse
import json
import subprocess
import sys
import time


DEFAULT_INSTANCE = "aicoresap"


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def cf_json(path: str) -> dict:
    r = run(["cf", "curl", path])
    r.check_returncode()
    return json.loads(r.stdout)


def wait_state(instance: str, name: str, timeout_s: int = 60) -> str:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        d = cf_json(f"/v3/service_credential_bindings?service_instance_names={instance}&names={name}")
        r = d.get("resources", [])
        if r:
            s = r[0].get("last_operation", {}).get("state")
            if s in ("succeeded", "failed"):
                return s
        time.sleep(3)
    return "timeout"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--instance", default=DEFAULT_INSTANCE)
    ap.add_argument("--probe-name", default="probe-x509-monitor")
    args = ap.parse_args()

    probe = args.probe_name
    inst = args.instance

    # best-effort cleanup if a prior probe is still around
    run(["cf", "delete-service-key", "-f", inst, probe])
    time.sleep(3)

    r = run(["cf", "create-service-key", inst, probe,
             "-c", '{"credential-type":"X509_GENERATED"}'])
    if r.returncode != 0:
        print(f"create failed: {r.stderr.strip()}")
        return 2

    state = wait_state(inst, probe)
    if state != "succeeded":
        print(f"probe did not reach succeeded state ({state}) — treating as still blocked")
        run(["cf", "delete-service-key", "-f", inst, probe])
        return 0

    raw = run(["cf", "service-key", inst, probe]).stdout
    i = raw.find("{")
    creds = json.loads(raw[i:]).get("credentials", {}) if i >= 0 else {}
    has_cert = bool(creds.get("certificate"))
    has_key  = bool(creds.get("key"))
    ctype    = creds.get("credential-type")

    run(["cf", "delete-service-key", "-f", inst, probe])

    print(f"instance={inst}  credential-type={ctype!r}  certificate_present={has_cert}  key_present={has_key}")
    if has_cert and has_key and ctype != "binding-secret":
        print(f"\n🎉 UNBLOCKED — broker now returns x509 credentials for plan on {inst}.")
        print("Next step: run the full aicoresap → VCAP migration (see scripts/sm_rotation/README.md § 'aicoresap').")
        return 10

    print("\nStill blocked — broker returned binding-secret despite x509 request.")
    print("Re-check next month or when SAP announces aicore x509 availability.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
