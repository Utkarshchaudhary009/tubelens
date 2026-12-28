#!/usr/bin/env bash
# t3-antigravity-auth.sh — carry encrypted Google/Antigravity OAuth tokens
# and ACP/CLI auth state across ephemeral remote-t3 runner restarts.
#
# Replaces the old inline backup/restore shell+python blocks in
# .github/workflows/remote-t3.yml with the same helper-script pattern used by
# t3-global-opencode.sh, t3-browser-profiles.sh, and t3-codex-auth.sh. Keeps
# the existing artifact name (antigravity-auth-enc), filename
# (antigravity-auth.tar.enc), and cache prefix (t3-antigravity-) so prior
# backups restore without forcing a re-login.
#
# Usage:
#   scripts/t3-antigravity-auth.sh backup
#     Reads and validates Antigravity OAuth token JSON bytes in memory
#     (requiring a non-empty string refresh_token, nested or flat, and a valid
#     T3 ACP token for every OAuth provider), packages exact validated bytes
#     plus aux state and authenticated ready ~/.t3/caches/antigravity*.json
#     snapshots into a tar.gz, and encrypts with TUNNEL_UPDATE_TOKEN
#     -> $GITHUB_WORKSPACE/.antigravity-restore/antigravity-auth.tar.enc
#     + $GITHUB_WORKSPACE/antigravity-auth.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-antigravity-auth.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, hardlinks, non-files, oversized members, invalid token JSON)
#     and atomically install each file back under $HOME (0600, parent dirs
#     0700). Falls back from cache to prior runs' antigravity-auth-enc
#     artifacts. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   HOME                   source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing openssl/token = skip.
#   GH_TOKEN               used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID          skipped during prior-run artifact fallback.
#
# Fail-open: never persists plaintext, never deletes/overwrites prior backups
# on missing/empty/invalid local tokens, and always exits 0 on restore (backup
# exits 2 when nothing valid is saved or save is aborted to preserve prior).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-antigravity-auth: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="antigravity-auth.tar.enc"
ARTIFACT_NAME="antigravity-auth-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.antigravity-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((10 * 1024 * 1024))
MAX_TOTAL_BYTES=$((50 * 1024 * 1024))

log() { echo "t3-antigravity-auth: $*"; }
skip() { echo "t3-antigravity-auth: $* (continuing)"; }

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
  tmp="$(mktemp /tmp/antigravity-auth-save-XXXXXX.tar.gz 2>/dev/null || echo /tmp/antigravity-auth-save.tar.gz)"
  enc_tmp="$(mktemp /tmp/antigravity-auth-enc-XXXXXX.enc 2>/dev/null || echo /tmp/antigravity-auth-enc.enc)"
  rm -f "$tmp" "$enc_tmp"

  rc=0
  python3 - "$HOME" "$tmp" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import glob, io, json, os, re, sys, tarfile

home, archive = sys.argv[1], sys.argv[2]
max_member, max_total = int(sys.argv[3]), int(sys.argv[4])
home_real = os.path.realpath(home)

token_patterns = [
    ".t3/userdata/providers/antigravity/*/antigravity-acp/antigravity-oauth-token",
    ".t3/userdata/providers/antigravity/*/antigravity-acp/jetski-standalone-oauth-token",
    ".t3/userdata/providers/antigravity/*/usage-home/.gemini/antigravity-cli/antigravity-oauth-token",
    ".t3/userdata/providers/antigravity/*/usage-home/.gemini/antigravity-cli/jetski-standalone-oauth-token",
    ".gemini/antigravity-cli/antigravity-oauth-token",
    ".gemini/antigravity-cli/jetski-standalone-oauth-token",
    ".gemini/jetski-standalone-oauth-token",
]
aux_patterns = [
    ".t3/userdata/providers/antigravity/*/antigravity-acp/settings.json",
    ".t3/userdata/providers/antigravity/*/antigravity-acp/cache/acp-auth-state.json",
    ".t3/userdata/providers/antigravity/*/antigravity-acp/jetski_state.pbtxt",
    ".t3/userdata/providers/antigravity/*/usage-home/.gemini/antigravity-cli/jetski_state.pbtxt",
    ".t3/userdata/providers/antigravity/*/usage-home/.gemini/antigravity-cli/settings.json",
    ".gemini/antigravity-cli/jetski_state.pbtxt",
    ".gemini/antigravity-cli/settings.json",
    ".config/antigravity/plugin-secrets.json",
]
cache_patterns = [
    ".t3/caches/antigravity.json",
    ".t3/caches/antigravity_*.json",
]
cache_re = re.compile(r"^\.t3/caches/antigravity(?:_[A-Za-z0-9_-]+)?\.json$")

def valid_antigravity_cache_bytes(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("driver") != "antigravity" or data.get("status") != "ready":
        return False
    auth = data.get("auth")
    if not isinstance(auth, dict) or auth.get("status") != "authenticated":
        return False
    models = data.get("models")
    return isinstance(models, list) and len(models) > 0

def safe_regular_file(full):
    if os.path.islink(full) or not os.path.isfile(full):
        return False
    real = os.path.realpath(full)
    return real.startswith(home_real + os.sep)

def valid_oauth_token_bytes(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    # Consumer tokens nest OAuth fields under "token"; jetski standalone
    # tokens are flat Go oauth2.Token JSON. Accept both, but require a
    # non-empty string refresh_token.
    tok = data.get("token")
    rt = tok.get("refresh_token") if isinstance(tok, dict) else data.get("refresh_token")
    return isinstance(rt, str) and bool(rt.strip())

def provider_requires_oauth(acp_dir):
    # T3 creates antigravity-acp/ for every provider regardless of auth method.
    # Only OAuth providers (settings auth type oauth-*) need a persisted token;
    # gemini-api-key / agent-platform providers do not. Missing/unreadable
    # settings stays conservative and requires one.
    try:
        with open(os.path.join(acp_dir, "settings.json"), "rb") as f:
            settings = json.loads(f.read().decode("utf-8"))
        auth = settings.get("auth") if isinstance(settings, dict) else None
        auth_type = auth.get("type") if isinstance(auth, dict) else None
        if isinstance(auth_type, str) and not auth_type.startswith("oauth"):
            return False
    except Exception:
        pass
    return True

entries = {}
valid_tokens = set()
total = 0

for pat in token_patterns:
    for full in sorted(glob.glob(os.path.join(home, pat))):
        if not os.path.exists(full):
            continue
        if not safe_regular_file(full):
            print(f"Unsafe token path: {full}; aborting save to preserve prior backup.")
            sys.exit(2)
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            print(f"Unreadable token file: {full}; aborting save to preserve prior backup.")
            sys.exit(2)
        if not raw or len(raw) > max_member or not valid_oauth_token_bytes(raw):
            print(f"Invalid/null/non-refreshable token file: {full}; aborting save to preserve prior backup.")
            sys.exit(2)
        rel = os.path.relpath(full, home).replace(os.sep, "/")
        if rel not in entries:
            total += len(raw)
            if total > max_total:
                print("Antigravity auth archive exceeds total size limit; aborting save.")
                sys.exit(2)
            entries[rel] = raw
        valid_tokens.add(rel)

authenticated_acp_dirs = set()
missing_acp_dirs = []
for prov_dir in sorted(glob.glob(os.path.join(home, ".t3/userdata/providers/antigravity/*"))):
    acp_dir = os.path.join(prov_dir, "antigravity-acp")
    if not os.path.isdir(acp_dir) or os.path.islink(acp_dir):
        continue
    if not provider_requires_oauth(acp_dir):
        continue
    prov_rel = os.path.relpath(acp_dir, home).replace(os.sep, "/")
    has_acp_token = any(
        rel in (f"{prov_rel}/antigravity-oauth-token", f"{prov_rel}/jetski-standalone-oauth-token")
        for rel in valid_tokens
    )
    if has_acp_token:
        authenticated_acp_dirs.add(prov_rel)
    else:
        missing_acp_dirs.append((acp_dir, prov_rel))

# Multi-account safety: if at least one ACP OAuth provider is signed in,
# warn and skip newly added / signed-out provider dirs instead of aborting
# backup for all accounts. Still abort when NO ACP provider has a valid token
# (single-account loss) or if any existing token file was invalid (above).
if missing_acp_dirs and not authenticated_acp_dirs:
    for acp_dir, _ in missing_acp_dirs:
        print(f"Missing valid ACP OAuth token in {acp_dir}; aborting save to preserve prior backup.")
    sys.exit(2)
skipped_acp_prefixes = tuple(f"{prov_rel}/" for _, prov_rel in missing_acp_dirs)
for acp_dir, _ in missing_acp_dirs:
    print(f"warning: skipping unauthenticated ACP dir {acp_dir} (keeping {len(authenticated_acp_dirs)} signed-in account(s)).")

if not valid_tokens:
    print("No valid Antigravity OAuth token found; skipping backup (preserving prior cache/artifact).")
    sys.exit(2)

for pat in aux_patterns:
    for full in sorted(glob.glob(os.path.join(home, pat))):
        if not safe_regular_file(full):
            continue
        rel = os.path.relpath(full, home).replace(os.sep, "/")
        if skipped_acp_prefixes and rel.startswith(skipped_acp_prefixes):
            continue
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if not raw or len(raw) > max_member:
            continue
        if rel not in entries:
            if total + len(raw) > max_total:
                print(f"Skipping oversized aux file (total limit): {rel}")
                continue
            total += len(raw)
            entries[rel] = raw

for pat in cache_patterns:
    for full in sorted(glob.glob(os.path.join(home, pat))):
        if not safe_regular_file(full):
            continue
        rel = os.path.relpath(full, home).replace(os.sep, "/")
        if not cache_re.match(rel):
            continue
        try:
            with open(full, "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if not raw or len(raw) > max_member:
            continue
        if not valid_antigravity_cache_bytes(raw):
            print(f"warning: skipping non-ready/unauthenticated Antigravity cache: {rel}")
            continue
        if rel not in entries:
            if total + len(raw) > max_total:
                print(f"Skipping oversized cache file (total limit): {rel}")
                continue
            total += len(raw)
            entries[rel] = raw

with tarfile.open(archive, "w:gz") as tf:
    for rel, raw in sorted(entries.items()):
        ti = tarfile.TarInfo(rel)
        ti.size = len(raw)
        ti.mode = 0o600
        tf.addfile(ti, io.BytesIO(raw))
print(f"Packaged {len(entries)} Antigravity auth/state file(s).")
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
  log "encrypted Antigravity auth -> $ART_ENC"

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
  tmp="$(mktemp /tmp/antigravity-auth-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/antigravity-auth-restore.tar.gz)"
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

token_patterns = [
    r"^\.t3/userdata/providers/antigravity/[^/]+/antigravity-acp/antigravity-oauth-token$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/antigravity-acp/jetski-standalone-oauth-token$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/antigravity-oauth-token$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/jetski-standalone-oauth-token$",
    r"^\.gemini/antigravity-cli/antigravity-oauth-token$",
    r"^\.gemini/antigravity-cli/jetski-standalone-oauth-token$",
    r"^\.gemini/jetski-standalone-oauth-token$",
]
aux_patterns = [
    r"^\.t3/userdata/providers/antigravity/[^/]+/antigravity-acp/settings\.json$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/antigravity-acp/cache/acp-auth-state\.json$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/antigravity-acp/jetski_state\.pbtxt$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/jetski_state\.pbtxt$",
    r"^\.t3/userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/settings\.json$",
    r"^\.gemini/antigravity-cli/jetski_state\.pbtxt$",
    r"^\.gemini/antigravity-cli/settings\.json$",
    r"^\.config/antigravity/plugin-secrets\.json$",
]
cache_patterns = [
    r"^\.t3/caches/antigravity(?:_[A-Za-z0-9_-]+)?\.json$",
]
token_res = [re.compile(p) for p in token_patterns]
aux_res = [re.compile(p) for p in aux_patterns]
cache_res = [re.compile(p) for p in cache_patterns]

def valid_antigravity_cache_bytes(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    if data.get("driver") != "antigravity" or data.get("status") != "ready":
        return False
    auth = data.get("auth")
    if not isinstance(auth, dict) or auth.get("status") != "authenticated":
        return False
    models = data.get("models")
    return isinstance(models, list) and len(models) > 0

def valid_oauth_token_bytes(raw):
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    tok = data.get("token")
    rt = tok.get("refresh_token") if isinstance(tok, dict) else data.get("refresh_token")
    return isinstance(rt, str) and bool(rt.strip())

def classify(name):
    if name.startswith("/") or name.startswith("./") or ".." in name.split("/"):
        return None
    if any(r.match(name) for r in token_res):
        return "token"
    if any(r.match(name) for r in aux_res):
        return "aux"
    if any(r.match(name) for r in cache_res):
        return "cache"
    return None

stage = tempfile.mkdtemp(prefix="antigravity-stage-", dir="/tmp")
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
            if kind == "token" and not valid_oauth_token_bytes(payload):
                raise ValueError(f"invalid OAuth token payload: {m.name}")
            if kind == "cache" and not valid_antigravity_cache_bytes(payload):
                raise ValueError(f"invalid Antigravity cache payload: {m.name}")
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
    print(f"Invalid antigravity auth archive: {exc}")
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
  chmod 700 "$HOME/.gemini" "$HOME/.gemini/antigravity-cli" "$HOME/.config/antigravity" "$HOME/.t3/userdata/providers" "$HOME/.t3/userdata/providers/antigravity" 2>/dev/null || true
  return 0
}

do_restore() {
  mask_token
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored Antigravity auth from cache"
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
    dl_dir="$(mktemp -d /tmp/antigravity-dl-XXXXXX 2>/dev/null || echo /tmp/antigravity-dl)"
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored Antigravity auth from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id $ARTIFACT_NAME failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; fresh Antigravity login will be needed (fail-open)"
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
