#!/usr/bin/env bash
# t3-qoder-auth.sh — carry encrypted Qoder CLI auth and minimal user config
# across ephemeral remote-t3 runner restarts.
#
# Archives ONLY the portable auth pair and minimal config under ~/.qoder:
#   - ~/.qoder/.auth/machine_id          (required: key material for .auth/user*)
#   - ~/.qoder/.auth/user                (prod encrypted credential blob)
#   - ~/.qoder/.auth/user.daily          (optional daily env credential blob)
#   - ~/.qoder/.auth/user.test           (optional test env credential blob)
#   - ~/.qoder/settings.json             (optional user config, e.g. model)
#   - ~/.qoder/state.json                (optional auth metadata, e.g. lastLoginMethod)
#   - ~/.qoder/mcp-oauth-tokens.json     (optional MCP OAuth tokens)
#
# Note: qodercli's credential store encrypts ~/.qoder/.auth/user* via WASM
# `credential_storage_encrypt(json, machine_id.slice(0, 16))` using ONLY the
# contents of ~/.qoder/.auth/machine_id (no OS keyring or hostname lookup when
# the file is present). Both files MUST be persisted and restored together.
#
# Intentionally excluded: logs, tmp, projects, session-env, shell-snapshots,
# sites, host-actions, plugins, entry, security-resources, .bin, .last-cleanup,
# installation_id, umid-cache-v2.json (VM fingerprint cache),
# .auth/.credential-transaction, .auth/*.lock, .auth/dynamic-*.json, and
# ~/.qodersec/ (downloaded binaries/logs).
#
# Uses the same helper-script pattern and TUNNEL_UPDATE_TOKEN openssl
# passphrase as t3-antigravity-auth.sh and t3-codex-auth.sh.
#
# Usage:
#   scripts/t3-qoder-auth.sh backup
#     Validates auth files in memory (requiring both a valid .auth/machine_id
#     and at least one valid .auth/user* credential blob), packages exact
#     validated bytes into a tar.gz, and encrypts with TUNNEL_UPDATE_TOKEN
#     -> $GITHUB_WORKSPACE/.qoder-restore/qoder-auth.tar.enc
#     + $GITHUB_WORKSPACE/qoder-auth.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-qoder-auth.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, hardlinks, non-files, oversized members, invalid payloads, and
#     incomplete auth pairs) and atomically install each file back under $HOME
#     (0600, parent dirs 0700). Falls back from cache to prior runs'
#     qoder-auth-enc artifacts. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   HOME                   source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing openssl/token = skip.
#   GH_TOKEN               used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID          skipped during prior-run artifact fallback.
#
# Fail-open: never persists plaintext, never deletes/overwrites prior backups
# on missing/empty/invalid local auth files, and always exits 0 on restore
# (backup exits 2 when nothing valid is saved or save is aborted).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-qoder-auth: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="qoder-auth.tar.enc"
ARTIFACT_NAME="qoder-auth-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.qoder-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((1 * 1024 * 1024))
MAX_TOTAL_BYTES=$((5 * 1024 * 1024))

log() { echo "t3-qoder-auth: $*"; }
skip() { echo "t3-qoder-auth: $* (continuing)"; }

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
  tmp="$(mktemp /tmp/qoder-auth-save-XXXXXX.tar.gz 2>/dev/null || echo /tmp/qoder-auth-save.tar.gz)"
  enc_tmp="$(mktemp /tmp/qoder-auth-enc-XXXXXX.enc 2>/dev/null || echo /tmp/qoder-auth-enc.enc)"
  rm -f "$tmp" "$enc_tmp"

  rc=0
  python3 - "$HOME" "$tmp" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import base64, binascii, io, json, os, re, sys, tarfile

home, archive = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])
home_real = os.path.realpath(home)

machine_id_rel = ".qoder/.auth/machine_id"
user_cred_rels = [
    ".qoder/.auth/user",
    ".qoder/.auth/user.daily",
    ".qoder/.auth/user.test",
]
aux_rels = [
    ".qoder/settings.json",
    ".qoder/state.json",
    ".qoder/mcp-oauth-tokens.json",
]
b64_re = re.compile(r"^[A-Za-z0-9+/=_-]+$")
machine_id_re = re.compile(r"^[\x21-\x7e]{16,256}$")

def safe_regular_file(full):
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    # Reject symlinked parent dirs under $HOME (e.g. ~/.qoder or ~/.qoder/.auth).
    rel = os.path.relpath(full, home)
    cur = home
    for part in rel.split(os.sep):
        cur = os.path.join(cur, part)
        if os.path.islink(cur):
            return False
    real = os.path.realpath(full)
    return real.startswith(home_real + os.sep)

def valid_machine_id(raw):
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return False
    return bool(machine_id_re.match(text))

def valid_user_cred(raw):
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return False
    if not text or not b64_re.match(text):
        return False
    # Standard base64 first, then urlsafe base64 fallback (padding normalized).
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded.encode("ascii"), validate=True) if decoder is base64.b64decode else decoder(padded.encode("ascii"))
            if len(decoded) >= 16:
                return True
        except (binascii.Error, ValueError):
            continue
    return False

def valid_json_dict(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    return isinstance(data, dict)

entries = {}
total = 0

def stage_required(rel, validator):
    global total
    full = os.path.join(home, rel)
    if not os.path.lexists(full):
        return False
    if not safe_regular_file(full):
        print(f"Unsafe Qoder auth path: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    try:
        with open(full, "rb") as f:
            raw = f.read()
    except OSError:
        print(f"Unreadable Qoder auth file: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    if not raw or len(raw) > max_member or not validator(raw):
        print(f"Invalid/empty Qoder auth file: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    if rel not in entries:
        total += len(raw)
        if total > max_total:
            print("Qoder auth archive exceeds total size limit; aborting save.")
            sys.exit(2)
        entries[rel] = raw
    return True

def stage_optional(rel, validator):
    global total
    full = os.path.join(home, rel)
    if not os.path.lexists(full) or not safe_regular_file(full):
        return
    try:
        with open(full, "rb") as f:
            raw = f.read()
    except OSError:
        return
    if not raw or len(raw) > max_member or not validator(raw):
        print(f"Skipping invalid/empty optional Qoder config: {rel}")
        return
    if rel not in entries:
        if total + len(raw) > max_total:
            print(f"Skipping oversized optional Qoder config (total limit): {rel}")
            return
        total += len(raw)
        entries[rel] = raw

have_machine_id = stage_required(machine_id_rel, valid_machine_id)
user_count = 0
for rel in user_cred_rels:
    if stage_required(rel, valid_user_cred):
        user_count += 1

if user_count == 0 or not have_machine_id:
    if user_count == 0 and not have_machine_id:
        print("No valid Qoder auth files found; skipping backup (preserving prior cache/artifact).")
    else:
        print("Incomplete Qoder auth pair (.auth/user* requires .auth/machine_id); aborting save to preserve prior backup.")
    sys.exit(2)

for rel in aux_rels:
    stage_optional(rel, valid_json_dict)

with tarfile.open(archive, "w:gz") as tf:
    for rel, raw in sorted(entries.items()):
        ti = tarfile.TarInfo(rel)
        ti.size = len(raw)
        ti.mode = 0o600
        tf.addfile(ti, io.BytesIO(raw))
print(f"Packaged {len(entries)} Qoder auth/config file(s).")
EOF

  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp" "$enc_tmp"
    if [ "$rc" -eq 2 ]; then
      return 2
    fi
    skip "archive creation failed; skipping backup (fail-open)"
    return 0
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
  log "encrypted Qoder auth -> $ART_ENC"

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
  tmp="$(mktemp /tmp/qoder-auth-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/qoder-auth-restore.tar.gz)"
  rm -f "$tmp"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -f "$tmp"
    return 1
  fi
  if ! python3 - "$tmp" "$HOME" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import base64, binascii, json, os, re, shutil, stat, sys, tarfile, tempfile

archive, home = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])

machine_id_re = re.compile(r"^\.qoder/\.auth/machine_id$")
user_cred_re = re.compile(r"^\.qoder/\.auth/user(\.(daily|test))?$")
aux_re = re.compile(r"^\.qoder/(settings|state|mcp-oauth-tokens)\.json$")
b64_re = re.compile(r"^[A-Za-z0-9+/=_-]+$")
machine_id_val_re = re.compile(r"^[\x21-\x7e]{16,256}$")

def valid_machine_id(raw):
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return False
    return bool(machine_id_val_re.match(text))

def valid_user_cred(raw):
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return False
    if not text or not b64_re.match(text):
        return False
    padded = text + ("=" * ((4 - len(text) % 4) % 4))
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            decoded = decoder(padded.encode("ascii"), validate=True) if decoder is base64.b64decode else decoder(padded.encode("ascii"))
            if len(decoded) >= 16:
                return True
        except (binascii.Error, ValueError):
            continue
    return False

def valid_json_dict(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    return isinstance(data, dict)

def classify(name):
    if name.startswith("/") or name.startswith("./") or ".." in name.split("/"):
        return None
    if machine_id_re.match(name):
        return "machine_id"
    if user_cred_re.match(name):
        return "user"
    if aux_re.match(name):
        return "aux"
    return None

stage = tempfile.mkdtemp(prefix="qoder-auth-stage-", dir="/tmp")
try:
    with tarfile.open(archive, "r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        total = 0
        seen = set()
        validated = []
        have_machine_id = False
        user_count = 0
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
            if kind == "machine_id":
                if not valid_machine_id(payload):
                    raise ValueError(f"invalid machine_id payload: {m.name}")
                have_machine_id = True
            elif kind == "user":
                if not valid_user_cred(payload):
                    raise ValueError(f"invalid user credential payload: {m.name}")
                user_count += 1
            elif kind == "aux":
                if not valid_json_dict(payload):
                    raise ValueError(f"invalid config JSON payload: {m.name}")
            stage_path = os.path.join(stage, m.name)
            os.makedirs(os.path.dirname(stage_path), mode=0o700, exist_ok=True)
            with open(stage_path, "wb") as dst:
                dst.write(payload)
            os.chmod(stage_path, stat.S_IRUSR | stat.S_IWUSR)
            validated.append((m.name, stage_path))

        if not have_machine_id or user_count == 0:
            raise ValueError("incomplete auth pair (requires .qoder/.auth/machine_id and .qoder/.auth/user*)")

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
    print(f"Invalid Qoder auth archive: {exc}")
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
  chmod 700 "$HOME/.qoder" "$HOME/.qoder/.auth" 2>/dev/null || true
  return 0
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored Qoder auth from cache"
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
    dl_dir="$(mktemp -d /tmp/qoder-dl-XXXXXX 2>/dev/null || echo /tmp/qoder-dl)"
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored Qoder auth from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; fresh Qoder login will be needed (fail-open)"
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
