#!/usr/bin/env bash
# t3-browser-profiles.sh — carry T3's headless Chrome profiles (cookies,
# saved logins, history, profile metadata) and agent-browser saved state
# across the ephemeral remote-t3 runner, encrypted at rest.
#
# Why this exists: every remote-t3 chain starts on a fresh ubuntu-latest VM.
# T3's preview browser stores Chrome user data under
# ~/.t3/userdata/server-browser/profiles (and reported-profiles.json), and
# agent-browser stores saved sessions / auth state under ~/.agent-browser.
# Without this helper every browser login is lost on each 5h restart.
#
# Usage:
#   scripts/t3-browser-profiles.sh backup
#     Archive the allowlisted browser state (caches, downloads, launchers,
#     locks and logs excluded) and encrypt with the TUNNEL_UPDATE_TOKEN
#     openssl passphrase (same key as the sqlite, antigravity, and global
#     opencode backups; rotating it invalidates older backups — fail-open)
#     -> $GITHUB_WORKSPACE/.browser-profiles-restore/browser-profiles.tar.enc
#     + $GITHUB_WORKSPACE/browser-profiles.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-browser-profiles.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, non-files, oversized members) and atomically install each file
#     back under $HOME. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   HOME                   source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing openssl/token = skip.
#
# Fail-open: never persists plaintext, and always exits 0 except backup
# exiting 2 when there is nothing to save (run-level guards handle it).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-browser-profiles: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ENC_NAME="browser-profiles.tar.enc"
CACHE_DIR="$GITHUB_WORKSPACE/.browser-profiles-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
MAX_MEMBER_BYTES=$((256 * 1024 * 1024))
MAX_TOTAL_BYTES=$((1024 * 1024 * 1024))

log() { echo "t3-browser-profiles: $*"; }
skip() { echo "t3-browser-profiles: $* (continuing)"; }

have_enc_tools() {
  if [ -z "${TUNNEL_UPDATE_TOKEN:-}" ]; then
    skip "TUNNEL_UPDATE_TOKEN not set; skipping $MODE (fail-open)"
    return 1
  fi
  if ! command -v openssl >/dev/null 2>&1; then
    skip "openssl missing; skipping $MODE (fail-open)"
    return 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    skip "python3 missing; skipping $MODE (fail-open)"
    return 1
  fi
  return 0
}

do_backup() {
  have_enc_tools || return 0
  umask 077

  local tmp
  tmp="$(mktemp /tmp/browser-profiles-XXXXXX.tar.gz 2>/dev/null || echo /tmp/browser-profiles.tar.gz)"
  rm -f "$tmp"
  local rc=0
  python3 - "$HOME" "$tmp" "$MAX_MEMBER_BYTES" <<'EOF' || rc=$?
import os, stat, sqlite3, sys, tarfile, tempfile, time
from pathlib import Path

home, archive, max_member = sys.argv[1], sys.argv[2], int(sys.argv[3])

EXCLUDED_DIRS = {
    "Cache",
    "Code Cache",
    "GPUCache",
    "DawnCache",
    "DawnGraphiteCache",
    "DawnWebGPUCache",
    "GraphiteDawnCache",
    "GrShaderCache",
    "ShaderCache",
    "Crashpad",
    "CacheStorage",
    "component_crx_cache",
    "extensions_crx_cache",
    "optimization_guide_model_store",
    "node_modules",
    ".git",
}
EXCLUDED_FILES = {
    "SingletonLock",
    "SingletonCookie",
    "SingletonSocket",
    "DevToolsActivePort",
    "chrome_debug.log",
    "browser_debug.log",
    ".DS_Store",
}
EXCLUDED_SUFFIXES = ("-wal", "-shm", "-journal", ".log", ".tmp", ".pid", ".sock")

def excluded_file(name):
    if name in EXCLUDED_FILES or name.startswith("Singleton"):
        return True
    return name.endswith(EXCLUDED_SUFFIXES)

def walk_regular(root, home_rel_prefix, excluded_dirs=EXCLUDED_DIRS):
    found = []
    if not os.path.isdir(root) or os.path.islink(root):
        return found
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in excluded_dirs
            and not os.path.islink(os.path.join(dirpath, d))
        )
        for name in sorted(filenames):
            if excluded_file(name):
                continue
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.join(home_rel_prefix, os.path.relpath(full, root))
            found.append((rel, full))
    return found

server_browser = os.path.join(home, ".t3", "userdata", "server-browser")
profiles_dir = os.path.join(server_browser, "profiles")
profile_files = walk_regular(profiles_dir, ".t3/userdata/server-browser/profiles")
agent_browser_dir = os.path.join(home, ".agent-browser")
agent_browser_files = walk_regular(
    agent_browser_dir,
    ".agent-browser",
    EXCLUDED_DIRS | {"cache", ".tmp"},
)

reported_rel = ".t3/userdata/server-browser/reported-profiles.json"
reported_full = os.path.join(home, reported_rel)
reported_files = []
try:
    st = os.lstat(reported_full)
    if stat.S_ISREG(st.st_mode) and not excluded_file(os.path.basename(reported_full)):
        reported_files.append((reported_rel, reported_full))
except OSError:
    pass

sensitive_count = len(profile_files) + len(agent_browser_files)
if sensitive_count == 0:
    print("No browser profiles or agent-browser state to back up; preserving prior backup.")
    sys.exit(2)

files = profile_files + reported_files + agent_browser_files

def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False

def snapshot_sqlite(path):
    tmp = tempfile.mkstemp(prefix="browser-sqlite-", dir="/tmp")
    os.close(tmp[0])
    tmp_path = tmp[1]
    src = None
    dst = None
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=0.5)
        dst = sqlite3.connect(tmp_path)
        busy_since = None
        hard_deadline = time.monotonic() + 30.0
        sql_ok = getattr(sqlite3, "SQLITE_OK", 0)

        def progress(status, _remaining, _total):
            nonlocal busy_since
            now = time.monotonic()
            if now >= hard_deadline:
                raise TimeoutError(f"sqlite backup timed out for {path}")
            if status != sql_ok:
                if busy_since is None:
                    busy_since = now
                elif now - busy_since >= 1.5:
                    raise TimeoutError(f"sqlite backup busy-locked for {path}")
            else:
                busy_since = None

        with dst:
            src.backup(dst, pages=64, progress=progress, sleep=0.05)
        dst.close()
        dst = None
        src.close()
        src = None
        return tmp_path
    except Exception:
        try:
            if src is not None:
                src.close()
        except Exception:
            pass
        try:
            if dst is not None:
                dst.close()
        except Exception:
            pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return None

total = 0
added = 0
with tarfile.open(archive, "w:gz") as tf:
    for rel, full in files:
        snap = snapshot_sqlite(full) if is_sqlite(full) else None
        read_path = snap or full
        try:
            st = os.stat(read_path)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                continue
            if st.st_size > max_member:
                print(f"Skipping oversized browser file: {rel} ({st.st_size} bytes)")
                continue
            ti = tarfile.TarInfo(rel)
            ti.size = st.st_size
            ti.mode = 0o600
            ti.uid = 0
            ti.gid = 0
            ti.uname = ""
            ti.gname = ""
            with open(read_path, "rb") as src_f:
                tf.addfile(ti, src_f)
            total += st.st_size
            added += 1
        except OSError:
            continue
        finally:
            if snap:
                try:
                    os.unlink(snap)
                except OSError:
                    pass

if added == 0:
    print("No readable browser files to back up; preserving prior backup.")
    try:
        os.unlink(archive)
    except OSError:
        pass
    sys.exit(2)

print(f"Packaged {added} browser file(s), {total} bytes.")
EOF
  if [ "$rc" -ne 0 ]; then
    rm -f "$tmp"
    if [ "$rc" -eq 2 ]; then
      return 2
    fi
    skip "archive creation failed; skipping backup (fail-open)"
    return 0
  fi

  if [ ! -s "$tmp" ]; then
    log "empty archive; nothing to back up"
    rm -f "$tmp"
    return 2
  fi
  rm -f "$ART_ENC"
  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$tmp" -out "$ART_ENC" 2>/dev/null || [ ! -s "$ART_ENC" ]; then
    skip "openssl encrypt failed; skipping backup (fail-open)"
    rm -f "$tmp" "$ART_ENC"
    return 0
  fi
  rm -f "$tmp"
  chmod 600 "$ART_ENC" 2>/dev/null || true
  log "encrypted browser profiles -> $ART_ENC"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "artifact_have=1" >> "$GITHUB_OUTPUT"
  fi
  mkdir -p "$CACHE_DIR" 2>/dev/null || true
  if cp "$ART_ENC" "$CACHE_ENC" 2>/dev/null && [ -s "$CACHE_ENC" ]; then
    chmod 600 "$CACHE_ENC" 2>/dev/null || true
    if [ -n "${GITHUB_OUTPUT:-}" ]; then
      echo "cache_have=1" >> "$GITHUB_OUTPUT"
    fi
  else
    skip "cache-path copy failed; artifact backup still uploaded (fail-open)"
  fi
  return 0
}

# Decrypt one candidate archive and install it atomically, member by member,
# only if every member passes the allowlist. Returns 1 to try the next
# candidate. $1 = path to .enc file.
try_restore() {
  local enc="$1" tmp
  [ -s "$enc" ] || return 1
  tmp="$(mktemp /tmp/browser-profiles-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/browser-profiles-restore.tar.gz)"
  rm -f "$tmp"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -f "$tmp"
    return 1
  fi
  if ! python3 - "$tmp" "$HOME" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import os, shutil, stat, sys, tarfile, tempfile

archive, home, max_member, max_total = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
allowed_exact = {".t3/userdata/server-browser/reported-profiles.json"}
allowed_prefixes = (
    ".t3/userdata/server-browser/profiles/",
    ".agent-browser/",
)
allowed_dirs = {
    ".t3/userdata/server-browser",
    ".t3/userdata/server-browser/profiles",
    ".agent-browser",
}

def normalize(name):
    if name.startswith("/") or name.startswith("./") or "\\" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)

def allowed_file(rel):
    if rel in allowed_exact:
        return True
    return any(rel.startswith(p) and len(rel) > len(p) for p in allowed_prefixes)

stage = tempfile.mkdtemp(prefix="browser-profiles-stage-", dir="/tmp")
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
            rel = normalize(m.name)
            if rel is None:
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.isdir():
                if rel not in allowed_dirs and not allowed_file(rel):
                    raise ValueError(f"unexpected tar dir path: {m.name}")
                continue
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            if not allowed_file(rel):
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.size > max_member:
                raise ValueError(f"oversized tar entry: {m.name} ({m.size} bytes)")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable tar entry: {m.name}")
            stage_path = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(stage_path), mode=0o700, exist_ok=True)
            with src, open(stage_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.chmod(stage_path, stat.S_IRUSR | stat.S_IWUSR)
            validated.append(rel)

    for rel in validated:
        dest = os.path.join(home, rel)
        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, mode=0o700, exist_ok=True)
        os.chmod(dest_dir, 0o700)
        stage_path = os.path.join(stage, rel)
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
    print(f"Restored {len(validated)} browser profile file(s).")
except Exception as exc:
    print(f"Invalid browser profiles archive: {exc}")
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
  return 0
}

do_restore() {
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" "$HOME/.t3/userdata/server-browser" "$HOME/.agent-browser" 2>/dev/null || true
  chmod 700 "$HOME/.t3/userdata/server-browser" "$HOME/.agent-browser" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored browser profiles from cache"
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
    dl_dir="$(mktemp -d /tmp/browser-profiles-dl-XXXXXX 2>/dev/null || echo /tmp/browser-profiles-dl)"
    if gh run download "$id" -n browser-profiles-enc -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored browser profiles from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id browser-profiles-enc failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable browser-profiles-enc backup found; starting with fresh browser profiles (fail-open)"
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
# backup returns 2 = "nothing to save" (guards decide); restore is fail-open.
exit "$RC"
