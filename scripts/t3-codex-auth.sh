#!/usr/bin/env bash
# t3-codex-auth.sh — carry encrypted OpenAI/Codex auth across ephemeral
# remote-t3 runner restarts.
#
# Archives both direct Codex CLI auth and T3 managed Codex credentials:
#   - ~/.codex/auth.json (default/direct CODEX_HOME)
#   - ~/.t3/userdata/providers/codex/<id>/shadow/auth.json (managed overlay)
#   - ~/.t3/userdata/providers/codex/<id>/auth.json (custom provider home)
#   - ~/.t3/userdata/secrets/provider-auth-<64hex>.bin (T3 ServerSecretStore
#     entries backing codex-chatgpt and codex-chatgpt-registration; never
#     sidecars like .sqlite/.lock or unrelated secrets)
#
# Uses the same helper-script pattern and TUNNEL_UPDATE_TOKEN openssl
# passphrase as t3-antigravity-auth.sh, t3-global-opencode.sh, and
# t3-browser-profiles.sh.
#
# Usage:
#   scripts/t3-codex-auth.sh backup
#     Validates every matched auth file in memory, packages exact validated
#     bytes into a tar.gz, and encrypts with TUNNEL_UPDATE_TOKEN
#     -> $GITHUB_WORKSPACE/.codex-restore/codex-auth.tar.enc
#     + $GITHUB_WORKSPACE/codex-auth.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-codex-auth.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, hardlinks, non-files, oversized members, invalid JSON) and
#     atomically install each file back under $HOME (0600, parent dirs 0700).
#     Falls back from cache to prior runs' codex-auth-enc artifacts. Runs
#     before `t3 serve`.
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
  echo "t3-codex-auth: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="codex-auth.tar.enc"
ARTIFACT_NAME="codex-auth-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.codex-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((1 * 1024 * 1024))
MAX_TOTAL_BYTES=$((10 * 1024 * 1024))

log() { echo "t3-codex-auth: $*"; }
skip() { echo "t3-codex-auth: $* (continuing)"; }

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
  tmp="$(mktemp /tmp/codex-auth-save-XXXXXX.tar.gz 2>/dev/null || echo /tmp/codex-auth-save.tar.gz)"
  enc_tmp="$(mktemp /tmp/codex-auth-enc-XXXXXX.enc 2>/dev/null || echo /tmp/codex-auth-enc.enc)"
  rm -f "$tmp" "$enc_tmp"

  rc=0
  python3 - "$HOME" "$tmp" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import glob, io, json, os, re, sys, tarfile

home, archive = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])
home_real = os.path.realpath(home)

auth_patterns = [
    ".codex/auth.json",
    ".t3/userdata/providers/codex/*/shadow/auth.json",
    ".t3/userdata/providers/codex/*/auth.json",
]
provider_auth_re = re.compile(r"^\.t3/userdata/secrets/provider-auth-[0-9a-f]{64}\.bin$")

def safe_regular_file(full):
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    real = os.path.realpath(full)
    return real.startswith(home_real + os.sep)

def has_text(obj):
    if isinstance(obj, str):
        return bool(obj.strip())
    if isinstance(obj, dict):
        return any(has_text(v) for v in obj.values())
    if isinstance(obj, list):
        return any(has_text(v) for v in obj)
    return False

def valid_codex_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    key = data.get("OPENAI_API_KEY")
    if isinstance(key, str) and key.strip():
        return True
    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        for field in ("refresh_token", "access_token", "id_token"):
            val = tokens.get(field)
            if isinstance(val, str) and val.strip():
                return True
    return False

def valid_provider_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if has_text(data):
        return True
    return any(k in data for k in ("activeClientId", "sessions", "profiles", "lastClientId"))

entries = {}
total = 0

def read_and_stage(full, rel, validator):
    global total
    if not os.path.exists(full):
        return
    if not safe_regular_file(full):
        print(f"Unsafe Codex auth path: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    try:
        with open(full, "rb") as f:
            raw = f.read()
    except OSError:
        print(f"Unreadable Codex auth file: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    if not raw or len(raw) > max_member or not validator(raw):
        print(f"Invalid/empty Codex auth file: {full}; aborting save to preserve prior backup.")
        sys.exit(2)
    if rel not in entries:
        total += len(raw)
        if total > max_total:
            print("Codex auth archive exceeds total size limit; aborting save.")
            sys.exit(2)
        entries[rel] = raw

for pat in auth_patterns:
    for full in sorted(glob.glob(os.path.join(home, pat))):
        rel = os.path.relpath(full, home).replace(os.sep, "/")
        read_and_stage(full, rel, valid_codex_auth)

secrets_dir = os.path.join(home, ".t3/userdata/secrets")
if os.path.isdir(secrets_dir) and not os.path.islink(secrets_dir):
    for name in sorted(os.listdir(secrets_dir)):
        rel = f".t3/userdata/secrets/{name}"
        if not provider_auth_re.match(rel):
            continue
        read_and_stage(os.path.join(secrets_dir, name), rel, valid_provider_auth)

if not entries:
    print("No valid Codex auth file found; skipping backup (preserving prior cache/artifact).")
    sys.exit(2)

with tarfile.open(archive, "w:gz") as tf:
    for rel, raw in sorted(entries.items()):
        ti = tarfile.TarInfo(rel)
        ti.size = len(raw)
        ti.mode = 0o600
        tf.addfile(ti, io.BytesIO(raw))
print(f"Packaged {len(entries)} Codex auth file(s).")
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
  log "encrypted Codex auth -> $ART_ENC"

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
  tmp="$(mktemp /tmp/codex-auth-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/codex-auth-restore.tar.gz)"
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

codex_auth_res = [
    re.compile(r"^\.codex/auth\.json$"),
    re.compile(r"^\.t3/userdata/providers/codex/[^/]+/shadow/auth\.json$"),
    re.compile(r"^\.t3/userdata/providers/codex/[^/]+/auth\.json$"),
]
provider_auth_re = re.compile(r"^\.t3/userdata/secrets/provider-auth-[0-9a-f]{64}\.bin$")

def has_text(obj):
    if isinstance(obj, str):
        return bool(obj.strip())
    if isinstance(obj, dict):
        return any(has_text(v) for v in obj.values())
    if isinstance(obj, list):
        return any(has_text(v) for v in obj)
    return False

def valid_codex_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    key = data.get("OPENAI_API_KEY")
    if isinstance(key, str) and key.strip():
        return True
    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        for field in ("refresh_token", "access_token", "id_token"):
            val = tokens.get(field)
            if isinstance(val, str) and val.strip():
                return True
    return False

def valid_provider_auth(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if has_text(data):
        return True
    return any(k in data for k in ("activeClientId", "sessions", "profiles", "lastClientId"))

def classify(name):
    if name.startswith("/") or name.startswith("./") or ".." in name.split("/"):
        return None
    if any(r.match(name) for r in codex_auth_res):
        return "codex"
    if provider_auth_re.match(name):
        return "provider"
    return None

stage = tempfile.mkdtemp(prefix="codex-auth-stage-", dir="/tmp")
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
            kind = classify(m.name)
            if kind is None:
                raise ValueError(f"unexpected tar entry path: {m.name}")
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
            validator = valid_codex_auth if kind == "codex" else valid_provider_auth
            if not validator(payload):
                raise ValueError(f"invalid auth payload: {m.name}")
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
    print(f"Invalid Codex auth archive: {exc}")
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
  chmod 700 "$HOME/.codex" "$HOME/.t3/userdata/secrets" "$HOME/.t3/userdata/providers" "$HOME/.t3/userdata/providers/codex" 2>/dev/null || true
  return 0
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored Codex auth from cache"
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
    dl_dir="$(mktemp -d /tmp/codex-dl-XXXXXX 2>/dev/null || echo /tmp/codex-dl)"
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored Codex auth from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; fresh Codex login will be needed (fail-open)"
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
