#!/usr/bin/env bash
# t3-storage-prune.sh — keep GitHub Actions storage bounded by deleting only
# superseded T3 backup generations, never by wall-clock age.
#
# Why: remote-t3 saves a ~500 MiB encrypted statev2 cache + artifact every
# run. Keeping every run's copy consumed ~15 GiB in a day. Pruning by date is
# unsafe: when coding pauses for months, the newest (only) backup is old by
# date yet is still the latest work. This script therefore groups backups by
# logical stream (key/artifact name + branch), keeps the newest
# KEEP_GENERATIONS copies in each group regardless of age, and deletes only
# older generations that a newer backup already superseded.
#
# It touches only T3-owned prefixes/artifact names; dependency weight caches
# (caramel, kokoro, setup-python, bun) and unrelated artifacts stay untouched.
#
# Environment:
#   GITHUB_REPOSITORY   owner/repo (provided by Actions) — required.
#   GH_TOKEN            token with actions:write (PAT or github.token).
#   KEEP_GENERATIONS    newest copies to retain per stream+branch (default 2,
#                       minimum 1).
#   DRY_RUN             "1" prints planned deletions without deleting.
#
# Fail-open: missing token/tooling or API errors never fail the job.
set -u

if [ -z "${GITHUB_REPOSITORY:-}" ]; then
  echo "t3-storage-prune: GITHUB_REPOSITORY not set; skipping."
  exit 0
fi
if [ -z "${GH_TOKEN:-}" ]; then
  echo "t3-storage-prune: GH_TOKEN not set; skipping (fail-open)."
  exit 0
fi
if ! command -v gh >/dev/null 2>&1 || ! command -v python3 >/dev/null 2>&1; then
  echo "t3-storage-prune: gh or python3 missing; skipping (fail-open)."
  exit 0
fi

KEEP="${KEEP_GENERATIONS:-2}"
case "$KEEP" in
  ''|*[!0-9]*) KEEP=2 ;;
esac
if [ "$KEEP" -lt 1 ]; then
  KEEP=1
fi
DRY_RUN="${DRY_RUN:-0}"
REPO="$GITHUB_REPOSITORY"
export GH_TOKEN

CACHE_TSV="$(gh api --paginate "repos/$REPO/actions/caches?per_page=100" \
  --jq '.actions_caches[] | [.id, .key, .ref, .created_at] | @tsv' 2>/dev/null || true)"
DELETE_CACHE_IDS="$(printf '%s\n' "$CACHE_TSV" | KEEP="$KEEP" python3 -c '
import os, sys

keep = int(os.environ["KEEP"])
streams = ("t3-sqlite", "t3-browser", "t3-global", "t3-state-enc", "t3-work", "t3-antigravity", "t3-codex", "t3-qoder", "t3-t3code", "t3-tailscale-certs", "blood-toolchain")

def stream_for(key):
    for prefix in streams:
        if key == prefix or key.startswith(prefix + "-"):
            return prefix
    return None

groups = {}
for raw in sys.stdin:
    line = raw.rstrip("\n")
    if not line:
        continue
    parts = line.split("\t")
    if len(parts) != 4:
        continue
    cid, key, ref, created = parts
    stream = stream_for(key)
    if stream is None:
        continue
    groups.setdefault((stream, ref), []).append((created, cid))

for items in groups.values():
    items.sort(reverse=True)
    for _, cid in items[keep:]:
        print(cid)
')"

ART_TSV="$(gh api --paginate "repos/$REPO/actions/artifacts?per_page=100" \
  --jq '.artifacts[] | select(.expired == false) | [.id, .name, (.workflow_run.head_branch // ""), .created_at] | @tsv' 2>/dev/null || true)"
DELETE_ART_IDS="$(printf '%s\n' "$ART_TSV" | KEEP="$KEEP" python3 -c '
import os, sys

keep = int(os.environ["KEEP"])
exact_names = {
    "t3-state",
    "t3-url",
    "t3-space-url",
    "t3-worker-url",
    "pybook-url",
    "pybook-tunnel-url",
    "afterlife-tunnel-url",
    "decision-tunnel-url",
    "tunnel-url",
}

def tracked(name):
    return name in exact_names or name.endswith("-enc")

groups = {}
for raw in sys.stdin:
    line = raw.rstrip("\n")
    if not line:
        continue
    parts = line.split("\t")
    if len(parts) != 4:
        continue
    aid, name, branch, created = parts
    if not tracked(name):
        continue
    groups.setdefault((name, branch), []).append((created, aid))

for items in groups.values():
    items.sort(reverse=True)
    for _, aid in items[keep:]:
        print(aid)
')"

deleted_caches=0
deleted_arts=0
for id in $DELETE_CACHE_IDS; do
  if [ "$DRY_RUN" = "1" ]; then
    echo "t3-storage-prune: [dry-run] would delete cache $id" >&2
    deleted_caches=$((deleted_caches + 1))
  elif gh api -X DELETE "repos/$REPO/actions/caches/$id" >/dev/null 2>&1; then
    deleted_caches=$((deleted_caches + 1))
  else
    echo "t3-storage-prune: cache delete failed for $id (fail-open)." >&2
  fi
done

for id in $DELETE_ART_IDS; do
  if [ "$DRY_RUN" = "1" ]; then
    echo "t3-storage-prune: [dry-run] would delete artifact $id" >&2
    deleted_arts=$((deleted_arts + 1))
  elif gh api -X DELETE "repos/$REPO/actions/artifacts/$id" >/dev/null 2>&1; then
    deleted_arts=$((deleted_arts + 1))
  else
    echo "t3-storage-prune: artifact delete failed for $id (fail-open)." >&2
  fi
done

echo "t3-storage-prune: kept newest $KEEP generation(s) per stream+branch; removed $deleted_caches cache(s) and $deleted_arts artifact(s)."
exit 0
