#!/usr/bin/env bash
# Print how much time is left on the current T3 GitHub Actions runner.
# Reads ~/.t3/userdata/runner-status.json (written by remote-t3.yml and
# remote-t3-space.yml). Falls back to `t3 serve` process uptime when running
# on an older runner without runner-status.json.
#
# Usage:
#   bash scripts/t3-time-left.sh          # human-readable
#   bash scripts/t3-time-left.sh --json   # JSON output for agents/scripts
set -euo pipefail

JSON_MODE=0
if [ "${1:-}" = "--json" ]; then
  JSON_MODE=1
fi

STATUS_FILE="${T3CODE_HOME:-$HOME/.t3}/userdata/runner-status.json"

python3 - "$STATUS_FILE" "$JSON_MODE" <<'PY'
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

status_file = sys.argv[1]
json_mode = sys.argv[2] == "1"
now = int(time.time())

def fmt_dur(sec: int) -> str:
    if sec <= 0:
        return "0m 0s"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m {s}s"
    return f"{m}m {s}s"

def fmt_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

data = None
source = "runner-status.json"
if os.path.isfile(status_file):
    try:
        with open(status_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict) and isinstance(raw.get("expires_epoch"), (int, float)):
            data = raw
    except Exception:
        data = None

if data is None:
    source = "ps-estimate"
    elapsed = None
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "etimes,args"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        for line in out.splitlines():
            if "t3 serve" in line and "node " not in line:
                parts = line.strip().split(None, 1)
                if parts and parts[0].isdigit():
                    elapsed = int(parts[0])
                    break
        if elapsed is None:
            for line in out.splitlines():
                if "t3 serve" in line:
                    parts = line.strip().split(None, 1)
                    if parts and parts[0].isdigit():
                        elapsed = int(parts[0])
                        break
    except Exception:
        elapsed = None

    if elapsed is None:
        msg = {"error": "no_status_or_running_t3_serve", "source": source}
        if json_mode:
            print(json.dumps(msg, indent=2))
        else:
            print("Could not find runner-status.json or a running `t3 serve` process.")
        sys.exit(1)

    max_seconds = 18000
    prewarm_seconds = 17640
    started = now - elapsed
    data = {
        "role": "primary",
        "run_id": os.environ.get("GITHUB_RUN_ID", ""),
        "started_epoch": started,
        "started_at": fmt_iso(started),
        "prewarm_epoch": started + prewarm_seconds,
        "prewarm_at": fmt_iso(started + prewarm_seconds),
        "expires_epoch": started + max_seconds,
        "expires_at": fmt_iso(started + max_seconds),
        "max_seconds": max_seconds,
        "tunnel_host": "",
    }

started_epoch = int(data.get("started_epoch", now))
expires_epoch = int(data["expires_epoch"])
prewarm_epoch = int(data.get("prewarm_epoch", expires_epoch))
elapsed_s = max(0, now - started_epoch)
remaining_s = max(0, expires_epoch - now)
prewarm_in_s = max(0, prewarm_epoch - now)

out = {
    "source": source,
    "role": data.get("role", "unknown"),
    "run_id": str(data.get("run_id", "")),
    "run_number": data.get("run_number"),
    "now_at": fmt_iso(now),
    "started_at": data.get("started_at") or fmt_iso(started_epoch),
    "prewarm_at": data.get("prewarm_at") or fmt_iso(prewarm_epoch),
    "expires_at": data.get("expires_at") or fmt_iso(expires_epoch),
    "elapsed_seconds": elapsed_s,
    "prewarm_in_seconds": prewarm_in_s,
    "remaining_seconds": remaining_s,
    "remaining_human": fmt_dur(remaining_s),
    "prewarm_in_human": fmt_dur(prewarm_in_s),
    "elapsed_human": fmt_dur(elapsed_s),
    "tunnel_host": data.get("tunnel_host", ""),
}

if json_mode:
    print(json.dumps(out, indent=2))
else:
    tag = f" ({source})" if source != "runner-status.json" else ""
    run_info = f" run={out['run_id']}" if out["run_id"] else ""
    print(f"T3 runner [{out['role']}{run_info}]{tag}")
    print(f"  Time left:    {out['remaining_human']} (until {out['expires_at']})")
    if prewarm_epoch < expires_epoch:
        print(f"  Pre-warm in:  {out['prewarm_in_human']} (at {out['prewarm_at']})")
    print(f"  Elapsed:      {out['elapsed_human']} (started {out['started_at']})")
    if out["tunnel_host"]:
        print(f"  Tunnel:       {out['tunnel_host']}")
PY
