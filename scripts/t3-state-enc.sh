#!/usr/bin/env bash
# t3-state-enc.sh — encrypt and restore T3 workspace/state snapshots
# (work.patch, state.json, t3-runtime.json, server-runtime.json,
# settings.json, caches/opencode.json, .t3-projects/) so zero plaintext
# state ever enters GitHub Actions caches or artifacts.
#
# Usage:
#   scripts/t3-state-enc.sh backup
#     Packages existing allowlisted files from $GITHUB_WORKSPACE into a tar.gz
#     and encrypts with TUNNEL_UPDATE_TOKEN (openssl aes-256-cbc -pbkdf2) ->
#     $GITHUB_WORKSPACE/t3-state.tar.enc (artifact) and
#     $GITHUB_WORKSPACE/.t3-state-restore/t3-state.tar.enc (cache).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#     Never falls back to plaintext if TUNNEL_UPDATE_TOKEN or openssl is absent.
#
#   scripts/t3-state-enc.sh restore
#     Decrypts + allowlist-validates t3-state.tar.enc (cache first, prior-run
#     t3-state-enc artifact fallback) and atomically restores files under
#     $GITHUB_WORKSPACE. Writes restored=1 to $GITHUB_OUTPUT on success.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing = skip (never plaintext).
#   GH_TOKEN               used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID          skipped during prior-run artifact fallback.
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-state-enc: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="t3-state.tar.enc"
ARTIFACT_NAME="t3-state-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.t3-state-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((50 * 1024 * 1024))
MAX_TOTAL_BYTES=$((100 * 1024 * 1024))

log() { echo "t3-state-enc: $*"; }
skip() { echo "t3-state-enc: $* (continuing)"; }

mask_token() {
  if [ "${GITHUB_ACTIONS:-}" = "true" ] && [ -n "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    echo "::add-mask::$TUNNEL_UPDATE_TOKEN"
  fi
}

have_enc_tools() {
  if [ -z "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    skip "TUNNEL_UPDATE_TOKEN not set; skipping $MODE (never uploads plaintext)"
    return 1
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    skip "openssl missing; skipping $MODE (never uploads plaintext)"
    return 1
  fi
  return 0
}

do_backup() {
  mask_token
  have_enc_tools || return 0
  umask 077

  local tmp enc_tmp rc
  tmp="$(mktemp /tmp/t3-state-save-XXXXXX.tar.gz)" || { skip "mktemp failed; skipping backup"; return 0; }
  enc_tmp="$(mktemp /tmp/t3-state-enc-XXXXXX.enc)" || { rm -f "$tmp"; skip "mktemp failed; skipping backup"; return 0; }
  rm -f "$tmp" "$enc_tmp"

  rc=0
  python3 - "$GITHUB_WORKSPACE" "$tmp" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import io, os, sys, tarfile

ws, archive = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])
ws_real = os.path.realpath(ws)

exact_files = [
    "work.patch",
    "state.json",
    "t3-runtime.json",
    "server-runtime.json",
    "settings.json",
    "caches/opencode.json",
]

def safe_regular(full):
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    return os.path.realpath(full).startswith(ws_real + os.sep)

entries = {}
total = 0

def add_file(rel, required=False):
    global total
    full = os.path.join(ws, rel)
    if not safe_regular(full):
        return
    try:
        with open(full, "rb") as f:
            raw = f.read()
    except OSError:
        if required:
            print(f"error: unreadable required state file {rel}; aborting backup to preserve prior complete snapshot.")
            sys.exit(2)
        return
    if len(raw) > max_member:
        if required:
            print(f"error: required state file {rel} exceeds {max_member} bytes ({len(raw)} bytes); aborting backup to preserve prior complete snapshot.")
            sys.exit(2)
        print(f"warning: skipping oversized optional file {rel} ({len(raw)} bytes)")
        return
    if total + len(raw) > max_total:
        if required:
            print(f"error: required state file {rel} exceeds total archive limit ({total + len(raw)} > {max_total}); aborting backup to preserve prior complete snapshot.")
            sys.exit(2)
        print(f"warning: skipping optional file over total limit: {rel}")
        return
    total += len(raw)
    entries[rel] = raw

# Pack required patches first so optional large files (like caches/opencode.json)
# can never crowd them out of the total archive budget.
add_file("work.patch", required=True)

proj_root = os.path.join(ws, ".t3-projects")
if os.path.isdir(proj_root) and not os.path.islink(proj_root):
    for root, dirs, files in os.walk(proj_root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not os.path.islink(os.path.join(root, d)))
        for fn in sorted(files):
            full = os.path.join(root, fn)
            rel = os.path.relpath(full, ws).replace(os.sep, "/")
            add_file(rel, required=True)

for rel in exact_files:
    if rel != "work.patch":
        add_file(rel, required=False)

if not entries:
    print("No T3 state files found; skipping encrypted archive.")
    sys.exit(2)

with tarfile.open(archive, "w:gz") as tf:
    for rel, raw in sorted(entries.items()):
        ti = tarfile.TarInfo(rel)
        ti.size = len(raw)
        ti.mode = 0o600
        tf.addfile(ti, io.BytesIO(raw))

print(f"Packaged {len(entries)} T3 state file(s) ({total} bytes uncompressed).")
EOF

  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp" "$enc_tmp"
    [ "$rc" -eq 2 ] && return 0
    skip "archive creation failed; skipping backup (never uploads plaintext)"
    return 0
  fi

  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$tmp" -out "$enc_tmp" 2>/dev/null || [ ! -s "$enc_tmp" ]; then
    skip "openssl encrypt failed; skipping backup (never uploads plaintext)"
    rm -f "$tmp" "$enc_tmp"
    return 0
  fi
  rm -f "$tmp"
  chmod 600 "$enc_tmp" 2>/dev/null || true

  if ! mv -f "$enc_tmp" "$ART_ENC" 2>/dev/null || [ ! -s "$ART_ENC" ]; then
    skip "could not write $ART_ENC; skipping backup"
    rm -f "$enc_tmp"
    return 0
  fi
  chmod 600 "$ART_ENC" 2>/dev/null || true
  log "encrypted T3 state -> $ART_ENC"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "artifact_have=1" >> "$GITHUB_OUTPUT"
  fi
  mkdir -p "$CACHE_DIR" 2>/dev/null || true
  local cache_tmp="$CACHE_ENC.tmp.$$"
  if cp "$ART_ENC" "$cache_tmp" 2>/dev/null && [ -s "$cache_tmp" ]; then
    chmod 600 "$cache_tmp" 2>/dev/null || true
    if mv -f "$cache_tmp" "$CACHE_ENC" 2>/dev/null; then
      chmod 600 "$CACHE_ENC" 2>/dev/null || true
      if [ -n "${GITHUB_OUTPUT:-}" ]; then
        echo "cache_have=1" >> "$GITHUB_OUTPUT"
      fi
    else
      rm -f "$cache_tmp"
      skip "cache-path move failed; artifact backup still uploaded"
    fi
  else
    rm -f "$cache_tmp"
    skip "cache-path copy failed; artifact backup still uploaded"
  fi
  return 0
}

try_restore() {
  local enc="$1" tmp
  [ -s "$enc" ] || return 1
  tmp="$(mktemp /tmp/t3-state-restore-XXXXXX.tar.gz)" || { skip "mktemp failed; skipping candidate"; return 1; }
  rm -f "$tmp"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -f "$tmp"
    return 1
  fi
  if ! python3 - "$tmp" "$GITHUB_WORKSPACE" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import os, re, shutil, stat, sys, tarfile, tempfile

archive, ws = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])

exact_files = {
    "work.patch",
    "state.json",
    "t3-runtime.json",
    "server-runtime.json",
    "settings.json",
    "caches/opencode.json",
}
proj_re = re.compile(r"^\.t3-projects/.+")

def allowed(name):
    if not name or name.startswith("/") or name.startswith("./") or "\\" in name:
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return name in exact_files or bool(proj_re.match(name))

stage = tempfile.mkdtemp(prefix="t3-state-stage-", dir="/tmp")
try:
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        total = 0
        validated = []
        for m in members:
            if m.islnk() or m.issym():
                raise ValueError(f"unsafe link tar entry: {m.name}")
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            if not allowed(m.name):
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.size < 0 or m.size > max_member:
                raise ValueError(f"invalid size for tar entry: {m.name} ({m.size} bytes)")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable tar entry: {m.name}")
            with src:
                payload = src.read()
            stage_path = os.path.join(stage, m.name)
            os.makedirs(os.path.dirname(stage_path), mode=0o700, exist_ok=True)
            with open(stage_path, "wb") as dst:
                dst.write(payload)
            os.chmod(stage_path, stat.S_IRUSR | stat.S_IWUSR)
            validated.append((m.name, stage_path))

    ws_real = os.path.realpath(ws)
    for name, stage_path in validated:
        dest = os.path.join(ws, name)
        if os.path.islink(dest):
            raise ValueError(f"refusing to overwrite symlink destination: {name}")
        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, exist_ok=True)
        dest_dir_real = os.path.realpath(dest_dir)
        if dest_dir_real != ws_real and not dest_dir_real.startswith(ws_real + os.sep):
            raise ValueError(f"destination escapes workspace via symlink: {name}")
        fd, tmp_dest = tempfile.mkstemp(prefix=".restore-", dir=dest_dir)
        try:
            with os.fdopen(fd, "wb") as dst, open(stage_path, "rb") as src_f:
                shutil.copyfileobj(src_f, dst)
            os.chmod(tmp_dest, stat.S_IRUSR | stat.S_IWUSR)
            os.replace(tmp_dest, dest)
        except Exception:
            try:
                os.unlink(tmp_dest)
            except OSError:
                pass
            raise
        print(f"Restored {dest}")
except Exception as exc:
    print(f"Invalid t3 state archive: {exc}")
    sys.exit(1)
finally:
    shutil.rmtree(stage, ignore_errors=True)
EOF
  then
    skip "archive failed validation; discarding candidate"
    rm -f "$tmp"
    return 1
  fi
  rm -f "$tmp"
  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "restored=1" >> "$GITHUB_OUTPUT"
  fi
  return 0
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored T3 state from cache"
      return 0
    fi
    skip "cached $ENC_NAME unusable; falling back to prior-run artifact"
    rm -f "$CACHE_ENC"
  fi

  if [ -z "${GH_TOKEN:-}" ]; then
    log "no GH_TOKEN; skipping artifact fallback (fail-open)"
    return 0
  fi
  local ids me id dl_dir
  me="${GITHUB_RUN_ID:-}"
  ids="$(gh run list --workflow remote-t3.yml --limit 10 --json databaseId --jq '.[].databaseId' 2>/dev/null || true)"
  for id in $ids; do
    [ "$id" = "$me" ] && continue
    dl_dir="$(mktemp -d /tmp/t3-state-dl-XXXXXX)" || { skip "mktemp failed; skipping artifact fallback"; return 0; }
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored T3 state from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found (legacy t3-work cache fallback may still apply)"
  return 0
}

case "$MODE" in
  backup) do_backup; RC=$? ;;
  restore) do_restore; RC=0 ;;
  *)
    echo "usage: $0 {backup|restore}" >&2
    exit 2
    ;;
esac
exit "$RC"
