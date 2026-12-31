#!/usr/bin/env bash
# t3-t3code-auth.sh — carry encrypted T3 Code issue tracker tokens,
# authenticated ACP auth-state caches, and T3 Connect identity/link secrets
# across ephemeral remote-t3 restarts.
#
# Archives ONLY:
#   - ~/.t3/userdata/secrets/issue-tracker-<id>-token.bin
#       (e.g. Linear token: issue-tracker-bGluZWFy-token.bin)
#   - ~/.t3/userdata/secrets/cloud-*.bin (durable credentials, identity
#       keypair, relay/endpoint config, mint key, and publish/webhook prefs;
#       excludes transient markers like cloud-cli-link-requested,
#       cloud-link-revoked, cloud-host-request, pending removals, nonce/jti)
#   - ~/.t3/userdata/secrets/server-signing-key.bin
#   - ~/.t3/caches/acp-auth-<64hex>.json
#       (ONLY entries with {"binding": "<non-empty>", "authenticated": true})
#
# Intentionally excluded: all other files under ~/.t3/userdata/secrets/
# (salt, uptime, replay markers, temp files/) and unauthenticated
# acp-auth-*.json entries.
#
# Uses the same helper-script pattern and TUNNEL_UPDATE_TOKEN openssl
# passphrase as t3-antigravity-auth.sh, t3-codex-auth.sh, and t3-qoder-auth.sh.
#
# Usage:
#   scripts/t3-t3code-auth.sh backup
#     Validates matching files in memory (requiring at least one valid issue
#     tracker token or authenticated ACP cache file), packages exact validated
#     bytes into a tar.gz, and encrypts with TUNNEL_UPDATE_TOKEN
#     -> $GITHUB_WORKSPACE/.t3code-restore/t3code-auth.tar.enc
#     + $GITHUB_WORKSPACE/t3code-auth.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-t3code-auth.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, hardlinks, non-files, oversized members, duplicates, and
#     invalid payloads) and atomically install each file back under $HOME
#     (0600, parent dirs 0700). Falls back from cache to prior runs'
#     t3code-auth-enc artifacts. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   HOME                   source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing openssl/token = skip.
#   GH_TOKEN               used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID          skipped during prior-run artifact fallback.
#
# Fail-open: never persists plaintext, never deletes/overwrites prior backups
# when nothing valid is present, and always exits 0 on restore (backup exits 2
# when nothing valid is saved or save is aborted).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-t3code-auth: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="t3code-auth.tar.enc"
ARTIFACT_NAME="t3code-auth-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.t3code-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((64 * 1024))
MAX_TOTAL_BYTES=$((1 * 1024 * 1024))

log() { echo "t3-t3code-auth: $*"; }
skip() { echo "t3-t3code-auth: $* (continuing)"; }

mask_token() {
  if [ "${GITHUB_ACTIONS:-}" = "true" ] && [ -n "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    echo "::add-mask::$TUNNEL_UPDATE_TOKEN"
  fi
}

have_enc_tools() {
  if [ -z "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    skip "TUNNEL_UPDATE_TOKEN not set; skipping $MODE (fail-open)"
    return 1
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    skip "openssl missing; skipping $MODE (fail-open)"
    return 1
  fi
  return 0
}

do_backup() {
  mask_token
  have_enc_tools || return 0
  umask 077

  local tmp enc_tmp rc
  tmp="$(mktemp /tmp/t3code-auth-save-XXXXXX.tar.gz 2>/dev/null || echo /tmp/t3code-auth-save.tar.gz)"
  enc_tmp="$(mktemp /tmp/t3code-auth-enc-XXXXXX.enc 2>/dev/null || echo /tmp/t3code-auth-enc.enc)"
  rm -f "$tmp" "$enc_tmp"

  rc=0
  python3 - "$HOME" "$tmp" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import io, json, os, re, sys, tarfile

home, archive = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])
home_real = os.path.realpath(home)

tracker_re = re.compile(r"^\.t3/userdata/secrets/issue-tracker-[A-Za-z0-9_-]+-token\.bin$")
acp_re = re.compile(r"^\.t3/caches/acp-auth-[0-9a-f]{64}\.json$")
connect_secret_files = {
    ".t3/userdata/secrets/cloud-cli-desired-link.bin",
    ".t3/userdata/secrets/cloud-cli-oauth-token.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-key-pair.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-private-key.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-public-key.bin",
    ".t3/userdata/secrets/cloud-linked-user-id.bin",
    ".t3/userdata/secrets/cloud-relay-url.bin",
    ".t3/userdata/secrets/cloud-relay-issuer.bin",
    ".t3/userdata/secrets/cloud-relay-environment-credential.bin",
    ".t3/userdata/secrets/cloud-endpoint-runtime-config.bin",
    ".t3/userdata/secrets/cloud-endpoint-confirmed-origin.bin",
    ".t3/userdata/secrets/cloud-mint-ed25519-public-key.bin",
    ".t3/userdata/secrets/cloud-mint-key-manifest.bin",
    ".t3/userdata/secrets/cloud-publish-agent-activity.bin",
    ".t3/userdata/secrets/cloud-hold-webhooks-while-offline.bin",
    ".t3/userdata/secrets/server-signing-key.bin",
}

def valid_acp_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    binding = data.get("binding")
    return data.get("authenticated") is True and isinstance(binding, str) and bool(binding.strip())

def is_safe_regular(full):
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    real = os.path.realpath(full)
    return real.startswith(home_real + os.sep)

entries = []
total = 0

secrets_dir = os.path.join(home, ".t3", "userdata", "secrets")
if os.path.isdir(secrets_dir) and not os.path.islink(secrets_dir):
    for name in sorted(os.listdir(secrets_dir)):
        rel = f".t3/userdata/secrets/{name}"
        if not (tracker_re.match(rel) or rel in connect_secret_files):
            continue
        full = os.path.join(home, rel)
        if not is_safe_regular(full):
            if rel in connect_secret_files:
                print(f"error: unsafe T3 Connect secret path {rel}; aborting save to preserve prior complete backup.")
                sys.exit(2)
            print(f"warning: skipping unsafe T3 Code secret path: {rel}")
            continue
        try:
            with open(full, "rb") as f:
                payload = f.read(max_member + 1)
        except OSError:
            if rel in connect_secret_files:
                print(f"error: unreadable T3 Connect secret {rel}; aborting save to preserve prior complete backup.")
                sys.exit(2)
            print(f"warning: skipping unreadable T3 Code secret: {rel}")
            continue
        if not payload or len(payload) > max_member:
            if rel in connect_secret_files:
                print(f"error: empty/oversized T3 Connect secret {rel}; aborting save to preserve prior complete backup.")
                sys.exit(2)
            print(f"warning: skipping empty/oversized T3 Code secret: {rel}")
            continue
        total += len(payload)
        if total > max_total:
            print("T3 Code auth archive exceeds total size limit; aborting save.")
            sys.exit(2)
        entries.append((rel, payload))

caches_dir = os.path.join(home, ".t3", "caches")
if os.path.isdir(caches_dir) and not os.path.islink(caches_dir):
    for name in sorted(os.listdir(caches_dir)):
        rel = f".t3/caches/{name}"
        if not acp_re.match(rel):
            continue
        full = os.path.join(home, rel)
        if not is_safe_regular(full):
            print(f"warning: skipping unsafe ACP auth cache path: {rel}")
            continue
        try:
            with open(full, "rb") as f:
                payload = f.read(max_member + 1)
        except OSError:
            print(f"warning: skipping unreadable ACP auth cache: {rel}")
            continue
        if not payload or len(payload) > max_member:
            print(f"warning: skipping empty/oversized ACP auth cache: {rel}")
            continue
        if not valid_acp_auth(payload):
            continue
        total += len(payload)
        if total > max_total:
            print("T3 Code auth archive exceeds total size limit; aborting save.")
            sys.exit(2)
        entries.append((rel, payload))

if not entries:
    print("No valid issue tracker tokens, T3 Connect secrets, or authenticated ACP caches found; skipping backup (preserving prior cache/artifact).")
    sys.exit(2)

with tarfile.open(archive, "w:gz") as tf:
    for rel, payload in entries:
        info = tarfile.TarInfo(name=rel)
        info.size = len(payload)
        info.mode = 0o600
        info.uid = 0
        info.gid = 0
        info.mtime = 0
        tf.addfile(info, io.BytesIO(payload))

print(f"Packaged {len(entries)} T3 Code auth/ACP file(s).")
EOF
  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp" "$enc_tmp"
    return "$rc"
  fi
  if [ ! -s "$tmp" ]; then
    log "empty archive; nothing to back up"
    rm -f "$tmp" "$enc_tmp"
    return 2
  fi
  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$tmp" -out "$enc_tmp" 2>/dev/null || [ ! -s "$enc_tmp" ]; then
    skip "openssl encrypt failed; skipping backup (fail-open)"
    rm -f "$tmp" "$enc_tmp"
    return 0
  fi
  rm -f "$tmp"
  chmod 600 "$enc_tmp" 2>/dev/null || true

  if ! mv -f "$enc_tmp" "$ART_ENC" 2>/dev/null || [ ! -s "$ART_ENC" ]; then
    skip "could not write $ART_ENC; skipping backup (fail-open)"
    rm -f "$enc_tmp"
    return 0
  fi
  chmod 600 "$ART_ENC" 2>/dev/null || true
  log "encrypted T3 Code auth -> $ART_ENC"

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
      skip "cache-path move failed; artifact backup still uploaded (fail-open)"
    fi
  else
    rm -f "$cache_tmp"
    skip "cache-path copy failed; artifact backup still uploaded (fail-open)"
  fi
  return 0
}

try_restore() {
  local enc="$1" tmp
  [ -s "$enc" ] || return 1
  tmp="$(mktemp /tmp/t3code-auth-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/t3code-auth-restore.tar.gz)"
  rm -f "$tmp"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -f "$tmp"
    return 1
  fi
  if ! python3 - "$tmp" "$HOME" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import json, os, re, shutil, stat, sys, tarfile, tempfile

archive, home = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])

tracker_re = re.compile(r"^\.t3/userdata/secrets/issue-tracker-[A-Za-z0-9_-]+-token\.bin$")
acp_re = re.compile(r"^\.t3/caches/acp-auth-[0-9a-f]{64}\.json$")
connect_secret_files = {
    ".t3/userdata/secrets/cloud-cli-desired-link.bin",
    ".t3/userdata/secrets/cloud-cli-oauth-token.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-key-pair.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-private-key.bin",
    ".t3/userdata/secrets/cloud-link-ed25519-public-key.bin",
    ".t3/userdata/secrets/cloud-linked-user-id.bin",
    ".t3/userdata/secrets/cloud-relay-url.bin",
    ".t3/userdata/secrets/cloud-relay-issuer.bin",
    ".t3/userdata/secrets/cloud-relay-environment-credential.bin",
    ".t3/userdata/secrets/cloud-endpoint-runtime-config.bin",
    ".t3/userdata/secrets/cloud-endpoint-confirmed-origin.bin",
    ".t3/userdata/secrets/cloud-mint-ed25519-public-key.bin",
    ".t3/userdata/secrets/cloud-mint-key-manifest.bin",
    ".t3/userdata/secrets/cloud-publish-agent-activity.bin",
    ".t3/userdata/secrets/cloud-hold-webhooks-while-offline.bin",
    ".t3/userdata/secrets/server-signing-key.bin",
}

def valid_acp_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    binding = data.get("binding")
    return data.get("authenticated") is True and isinstance(binding, str) and bool(binding.strip())

def classify(name):
    if name.startswith("/") or name.startswith("./") or ".." in name.split("/"):
        return None
    if tracker_re.match(name) or name in connect_secret_files:
        return "secret"
    if acp_re.match(name):
        return "acp"
    return None

stage = tempfile.mkdtemp(prefix="t3code-auth-stage-", dir="/tmp")
try:
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        total = 0
        seen = set()
        validated = []
        for m in members:
            if m.islnk() or m.issym():
                raise ValueError(f"unsafe link tar entry: {m.name}")
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            kind = classify(m.name)
            if kind is None:
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.name in seen:
                raise ValueError(f"duplicate tar entry path: {m.name}")
            seen.add(m.name)
            if m.size <= 0 or m.size > max_member:
                raise ValueError(f"invalid size for tar entry: {m.name} ({m.size} bytes)")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable tar entry: {m.name}")
            with src:
                payload = src.read()
            if kind == "acp" and not valid_acp_auth(payload):
                raise ValueError(f"invalid ACP auth cache payload: {m.name}")
            stage_path = os.path.join(stage, m.name)
            os.makedirs(os.path.dirname(stage_path), mode=0o700, exist_ok=True)
            with open(stage_path, "wb") as dst:
                dst.write(payload)
            os.chmod(stage_path, stat.S_IRUSR | stat.S_IWUSR)
            validated.append((m.name, stage_path))

    for name, stage_path in validated:
        dest = os.path.join(home, name)
        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, mode=0o700, exist_ok=True)
        if os.path.islink(dest):
            raise ValueError(f"refusing to overwrite symlink destination: {dest}")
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
    print(f"Invalid T3 Code auth archive: {exc}")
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
  chmod 700 "$HOME/.t3/userdata/secrets" 2>/dev/null || true
  return 0
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored T3 Code auth from cache"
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
    dl_dir="$(mktemp -d /tmp/t3code-dl-XXXXXX 2>/dev/null || echo /tmp/t3code-dl)"
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored T3 Code auth from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; continuing without cached issue-tracker/ACP state (fail-open)"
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
