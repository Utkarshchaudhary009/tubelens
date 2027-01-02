#!/usr/bin/env bash
# t3-dot-t3-enc.sh — persist remaining ~/.t3 state (attachments, keybindings,
# themes, provider conversation/brain data, caches, scratch, workflows, tools,
# usage caches) across ephemeral remote-t3 restarts, encrypted at rest, with
# rolling age-based retention (default 7 days).
#
# Excludes trees already managed by dedicated encrypted streams, re-seeded
# runtimes/weights, live locks, logs, and secrets:
#   - ~/.t3/worktrees             (t3-worktrees-enc.sh)
#   - ~/.t3/runtime               (re-installed via npm install -g t3@latest)
#   - ~/.t3/userdata/speech       (re-seeded SHA256-verified models/runtime)
#   - ~/.t3/userdata/secrets      (t3-t3code-auth.sh; excludes replay markers)
#   - ~/.t3/userdata/server-browser (t3-browser-profiles.sh)
#   - ~/.t3/userdata/logs, provider-processes, opencode-servers,
#     server-owner-machines, server-owner.sqlite*, runner-status.json
#   - ~/.t3/userdata/statev2.sqlite*, state.sqlite* (t3-sqlite-enc.sh)
#   - ~/.t3/userdata/{settings.json,server-runtime.json,environment-id}
#     and ~/.t3/caches/opencode.json (t3-state-enc.sh, scrubbed)
#   - ~/.t3/caches/{acp-auth-*.json,antigravity.json,antigravity_*.json,npm}
#   - ~/.t3/userdata/providers/antigravity/* auth/runtime/log/crash files
#     (t3-antigravity-auth.sh owns tokens, settings.json, jetski_state.pbtxt,
#      and cache/acp-auth-state.json)
#   - Any symlink/hardlink/special file, *-wal/-shm/-journal, *.sqlite*,
#     *.log, *.pid, *.sock, *.lock, *.enc, *oauth-token*, auth.json, etc.
#
# Compression (zstd -3, fallback gzip -3) runs BEFORE openssl aes-256-cbc
# -pbkdf2 encryption using TUNNEL_UPDATE_TOKEN.
#
# File mtimes are preserved in the archive and restored via os.utime so the
# 7-day TTL advances accurately across ephemeral 5h runner restarts. Files
# older than T3_HOME_MAX_AGE_DAYS are deleted from the persisted scope during
# backup and skipped during both backup and restore.
#
# Usage:
#   scripts/t3-dot-t3-enc.sh backup
#     Prunes expired files in the persisted scope, packages eligible files,
#     compresses + encrypts ->
#       $GITHUB_WORKSPACE/.t3-dot-t3-restore/t3-dot-t3.tar.<ext>.enc
#     Writes have=1 and artifact_path=<path> to $GITHUB_OUTPUT when set.
#   scripts/t3-dot-t3-enc.sh restore
#     Decrypts + decompresses + allowlist-validates (cache first, prior-run
#     t3-dot-t3-enc artifact fallback), skips expired/excluded entries, and
#     atomically installs back under $HOME/.t3 preserving mtimes. Fail-open
#     (always exits 0 on restore).
#
# Environment:
#   GITHUB_WORKSPACE      required.
#   HOME                  source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN   openssl passphrase; missing = skip (never plaintext).
#   GH_TOKEN              used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID         skipped during prior-run artifact fallback.
#   T3_HOME_MAX_AGE_DAYS  retention window in days (default 7, min 1).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-dot-t3-enc: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ARCHIVE_BASE="t3-dot-t3.tar"
ARTIFACT_NAME="t3-dot-t3-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.t3-dot-t3-restore"
T3_ROOT="$HOME/.t3"
MAX_AGE_DAYS="${T3_HOME_MAX_AGE_DAYS:-7}"
case "$MAX_AGE_DAYS" in
  ''|*[!0-9]*) MAX_AGE_DAYS=7 ;;
esac
if [ "$MAX_AGE_DAYS" -lt 1 ]; then
  MAX_AGE_DAYS=1
fi
MAX_MEMBER_BYTES=$((64 * 1024 * 1024))
MAX_TOTAL_BYTES=$((512 * 1024 * 1024))

log() { echo "t3-dot-t3-enc: $*"; }
skip() { echo "t3-dot-t3-enc: $* (continuing)"; }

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
  if ! command -v python3 >/dev/null 2>&1; then
    skip "python3 missing; skipping $MODE (never uploads plaintext)"
    return 1
  fi
  return 0
}

find_candidate() {
  local dir="$1" f
  for f in "$dir/$ARCHIVE_BASE.zst.enc" "$dir/$ARCHIVE_BASE.gz.enc" "$dir/$ARCHIVE_BASE.enc"; do
    if [ -s "$f" ]; then
      printf '%s\n' "$f"
      return 0
    fi
  done
  return 1
}

do_backup() {
  mask_token
  have_enc_tools || return 0
  umask 077

  if [ ! -d "$T3_ROOT" ] || [ -L "$T3_ROOT" ]; then
    log "no $T3_ROOT directory to back up; skipping."
    return 0
  fi

  local tar_tmp comp enc_tmp ext out_path raw_bytes enc_bytes rc
  tar_tmp="$(mktemp /tmp/t3-dot-t3-save-XXXXXX.tar)" || { skip "mktemp failed"; return 0; }
  rm -f "$tar_tmp"

  rc=0
  python3 - "$T3_ROOT" "$tar_tmp" "$MAX_AGE_DAYS" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import os, re, sqlite3, stat, sys, tarfile, tempfile, time
from pathlib import Path

t3_root, archive = sys.argv[1], sys.argv[2]
max_age_days = int(sys.argv[3])
max_member = int(sys.argv[4])
max_total = int(sys.argv[5])

now = time.time()
cutoff = now - (max_age_days * 86400)

EXCLUDED_DIRS = {
    "worktrees",
    "runtime",
    "userdata/speech",
    "userdata/secrets",
    "userdata/server-browser",
    "userdata/logs",
    "userdata/provider-processes",
    "userdata/opencode-servers",
    "userdata/server-owner-machines",
    "userdata/relay-clients",
    "caches/npm",
}
EXCLUDED_DIR_NAMES = {
    "node_modules",
    ".git",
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
}
EXCLUDED_FILES = {
    "userdata/statev2.sqlite",
    "userdata/state.sqlite",
    "userdata/server-owner.sqlite",
    "userdata/settings.json",
    "userdata/server-runtime.json",
    "userdata/environment-id",
    "userdata/runner-status.json",
    "caches/opencode.json",
}
EXCLUDED_PATTERNS = (
    re.compile(r"^userdata/statev2\.sqlite(\..*)?(-wal|-shm|-journal)?$"),
    re.compile(r"^userdata/state\.sqlite(\..*)?(-wal|-shm|-journal)?$"),
    re.compile(r"^userdata/server-owner\.sqlite(-wal|-shm|-journal)?$"),
    re.compile(r"^caches/acp-auth-[0-9a-f]{64}\.json$"),
    re.compile(r"^caches/antigravity(_[^/]+)?\.json$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/(antigravity-oauth-token|jetski-standalone-oauth-token|settings\.json|jetski_state\.pbtxt)$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/cache/acp-auth-state\.json$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/(log|crashes|builtin|bin)(/|$)"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/(antigravity-oauth-token|jetski-standalone-oauth-token|settings\.json|jetski_state\.pbtxt)$"),
)
EXCLUDED_SUFFIXES = (
    "-wal",
    "-shm",
    "-journal",
    ".log",
    ".pid",
    ".sock",
    ".lock",
    ".enc",
    ".sqlite",
    ".sqlite3",
    ".tmp",
)
EXCLUDED_BASENAMES = {
    "auth.json",
    "credentials.json",
    ".DS_Store",
}

def is_excluded_dir(rel):
    if rel in EXCLUDED_DIRS:
        return True
    if os.path.basename(rel) in EXCLUDED_DIR_NAMES:
        return True
    return any(p.match(rel) for p in EXCLUDED_PATTERNS)

def is_excluded_file(rel):
    if rel in EXCLUDED_FILES:
        return True
    if any(p.match(rel) for p in EXCLUDED_PATTERNS):
        return True
    base = os.path.basename(rel)
    base_l = base.lower()
    if base in EXCLUDED_BASENAMES or base.startswith("Singleton"):
        return True
    if "oauth-token" in base_l:
        return True
    if base_l.endswith(EXCLUDED_SUFFIXES):
        return True
    if ".sqlite-" in base_l or ".sqlite3-" in base_l:
        return True
    return False

def is_sqlite(path):
    try:
        with open(path, "rb") as f:
            return f.read(16) == b"SQLite format 3\x00"
    except OSError:
        return False

def snapshot_sqlite(path):
    fd, tmp_path = tempfile.mkstemp(prefix="t3-dot-t3-sqlite-", dir="/tmp")
    os.close(fd)
    src = None
    dst = None
    try:
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=2)
        dst = sqlite3.connect(tmp_path)
        with dst:
            src.backup(dst)
        dst.close()
        dst = None
        src.close()
        src = None
        return tmp_path
    except Exception:
        for conn in (dst, src):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return None

root_real = os.path.realpath(t3_root)
expired_files = 0
expired_dirs = 0
skipped_oversized = 0
total = 0
added = 0
candidate_empty_dirs = []

# Collect regular files and prune expired files inside the persisted scope.
entries = []
for dirpath, dirnames, filenames in os.walk(t3_root, topdown=True, followlinks=False):
    rel_dir = os.path.relpath(dirpath, t3_root).replace(os.sep, "/")
    if rel_dir == ".":
        rel_dir = ""
    kept_dirs = []
    for d in sorted(dirnames):
        full_d = os.path.join(dirpath, d)
        rel_d = f"{rel_dir}/{d}" if rel_dir else d
        if os.path.islink(full_d) or is_excluded_dir(rel_d):
            continue
        kept_dirs.append(d)
        if rel_dir:
            candidate_empty_dirs.append((rel_d.count("/"), full_d))
    dirnames[:] = kept_dirs

    for fn in sorted(filenames):
        rel = f"{rel_dir}/{fn}" if rel_dir else fn
        if is_excluded_file(rel):
            continue
        full = os.path.join(dirpath, fn)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if not os.path.realpath(full).startswith(root_real + os.sep):
            continue
        if st.st_mtime < cutoff:
            try:
                os.unlink(full)
                expired_files += 1
            except OSError:
                pass
            continue
        if st.st_size > max_member:
            print(f"Skipping oversized .t3 file: {rel} ({st.st_size} bytes)")
            skipped_oversized += 1
            continue
        entries.append((rel, full, st))

# Remove nested directories emptied by expiration (never touch top-level dirs).
for _, full_d in sorted(candidate_empty_dirs, reverse=True):
    try:
        os.rmdir(full_d)
        expired_dirs += 1
    except OSError:
        pass

if not entries:
    print(f"No eligible ~/.t3 files to back up (pruned {expired_files} expired file(s), {expired_dirs} empty dir(s)).")
    sys.exit(2)

with tarfile.open(archive, "w") as tf:
    for rel, full, orig_st in entries:
        snap = snapshot_sqlite(full) if is_sqlite(full) else None
        read_path = snap or full
        try:
            st = os.stat(read_path)
            if not stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > max_member:
                print(f"Skipping oversized .t3 file after snapshot: {rel} ({st.st_size} bytes)")
                skipped_oversized += 1
                continue
            if total + st.st_size > max_total:
                print(f"Reached total archive limit ({max_total} bytes); stopping before {rel}")
                break
            ti = tarfile.TarInfo(rel)
            ti.size = st.st_size
            ti.mode = 0o700 if (orig_st.st_mode & 0o100) else 0o600
            ti.mtime = int(min(orig_st.st_mtime, now))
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
    print(f"No readable ~/.t3 files packaged (pruned {expired_files} expired file(s)).")
    try:
        os.unlink(archive)
    except OSError:
        pass
    sys.exit(2)

print(
    f"Packaged {added} ~/.t3 file(s) ({total} bytes uncompressed; "
    f"pruned {expired_files} expired file(s), {expired_dirs} empty dir(s), "
    f"skipped {skipped_oversized} oversized)."
)
EOF

  if [ "$rc" -ne 0 ]; then
    rm -f "$tar_tmp"
    [ "$rc" -eq 2 ] && return 0
    skip "archive creation failed"
    return 0
  fi
  if [ ! -s "$tar_tmp" ]; then
    rm -f "$tar_tmp"
    return 0
  fi
  raw_bytes="$(wc -c < "$tar_tmp" | tr -d ' ')"

  if command -v zstd >/dev/null 2>&1; then
    ext="zst"
    comp="$(mktemp /tmp/t3-dot-t3-comp-XXXXXX.zst)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! zstd -3 -T0 -q -f -o "$comp" "$tar_tmp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$tar_tmp" "$comp"
      skip "zstd compression failed"
      return 0
    fi
  elif command -v gzip >/dev/null 2>&1; then
    ext="gz"
    comp="$(mktemp /tmp/t3-dot-t3-comp-XXXXXX.gz)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! gzip -3 -c "$tar_tmp" > "$comp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$tar_tmp" "$comp"
      skip "gzip compression failed"
      return 0
    fi
  else
    ext=""
    comp="$tar_tmp"
    log "neither zstd nor gzip found; encrypting uncompressed archive."
  fi
  [ "$comp" != "$tar_tmp" ] && rm -f "$tar_tmp"

  enc_tmp="$(mktemp /tmp/t3-dot-t3-enc-XXXXXX.enc)" || { rm -f "$comp"; skip "mktemp failed"; return 0; }
  rm -f "$enc_tmp"
  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$comp" -out "$enc_tmp" 2>/dev/null || [ ! -s "$enc_tmp" ]; then
    rm -f "$comp" "$enc_tmp"
    skip "openssl encrypt failed"
    return 0
  fi
  rm -f "$comp"
  chmod 600 "$enc_tmp" 2>/dev/null || true

  mkdir -p "$CACHE_DIR" 2>/dev/null || { rm -f "$enc_tmp"; skip "could not create $CACHE_DIR"; return 0; }
  rm -f "$CACHE_DIR/$ARCHIVE_BASE.zst.enc" "$CACHE_DIR/$ARCHIVE_BASE.gz.enc" "$CACHE_DIR/$ARCHIVE_BASE.enc"
  if [ -n "$ext" ]; then
    out_path="$CACHE_DIR/$ARCHIVE_BASE.$ext.enc"
  else
    out_path="$CACHE_DIR/$ARCHIVE_BASE.enc"
  fi
  if ! mv -f "$enc_tmp" "$out_path" 2>/dev/null || [ ! -s "$out_path" ]; then
    rm -f "$enc_tmp"
    skip "could not move encrypted archive to $out_path"
    return 0
  fi
  chmod 600 "$out_path" 2>/dev/null || true
  enc_bytes="$(wc -c < "$out_path" | tr -d ' ')"
  log "backed up ~/.t3 extras ($raw_bytes B raw -> $enc_bytes B encrypted ${ext:-raw}, retention=${MAX_AGE_DAYS}d) -> $out_path"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "have=1" >> "$GITHUB_OUTPUT"
    echo "artifact_path=$out_path" >> "$GITHUB_OUTPUT"
  fi
  return 0
}

try_restore() {
  local enc="$1" dec tar_tmp
  [ -s "$enc" ] || return 1
  dec="$(mktemp /tmp/t3-dot-t3-dec-XXXXXX)" || { skip "mktemp failed"; return 1; }
  rm -f "$dec"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$dec" 2>/dev/null || [ ! -s "$dec" ]; then
    rm -f "$dec"
    skip "decrypt failed for $(basename "$enc") (wrong token or corrupt backup)"
    return 1
  fi

  case "$enc" in
    *.zst.enc)
      if ! command -v zstd >/dev/null 2>&1; then
        rm -f "$dec"
        skip "zstd missing; cannot decompress $(basename "$enc")"
        return 1
      fi
      tar_tmp="$(mktemp /tmp/t3-dot-t3-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
      rm -f "$tar_tmp"
      if ! zstd -d -q -f -o "$tar_tmp" "$dec" 2>/dev/null || [ ! -s "$tar_tmp" ]; then
        rm -f "$dec" "$tar_tmp"
        skip "zstd decompress failed for $(basename "$enc")"
        return 1
      fi
      rm -f "$dec"
      ;;
    *.gz.enc)
      if ! command -v gzip >/dev/null 2>&1; then
        rm -f "$dec"
        skip "gzip missing; cannot decompress $(basename "$enc")"
        return 1
      fi
      tar_tmp="$(mktemp /tmp/t3-dot-t3-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
      rm -f "$tar_tmp"
      if ! gzip -d -c "$dec" > "$tar_tmp" 2>/dev/null || [ ! -s "$tar_tmp" ]; then
        rm -f "$dec" "$tar_tmp"
        skip "gzip decompress failed for $(basename "$enc")"
        return 1
      fi
      rm -f "$dec"
      ;;
    *)
      tar_tmp="$dec"
      ;;
  esac

  if ! python3 - "$tar_tmp" "$T3_ROOT" "$MAX_AGE_DAYS" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import os, re, shutil, stat, sys, tarfile, tempfile, time

archive, t3_root = sys.argv[1], sys.argv[2]
max_age_days = int(sys.argv[3])
max_member = int(sys.argv[4])
max_total = int(sys.argv[5])

now = time.time()
cutoff = now - (max_age_days * 86400)

EXCLUDED_DIRS = {
    "worktrees",
    "runtime",
    "userdata/speech",
    "userdata/secrets",
    "userdata/server-browser",
    "userdata/logs",
    "userdata/provider-processes",
    "userdata/opencode-servers",
    "userdata/server-owner-machines",
    "userdata/relay-clients",
    "caches/npm",
}
EXCLUDED_DIR_NAMES = {
    "node_modules",
    ".git",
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
}
EXCLUDED_FILES = {
    "userdata/statev2.sqlite",
    "userdata/state.sqlite",
    "userdata/server-owner.sqlite",
    "userdata/settings.json",
    "userdata/server-runtime.json",
    "userdata/environment-id",
    "userdata/runner-status.json",
    "caches/opencode.json",
}
EXCLUDED_PATTERNS = (
    re.compile(r"^userdata/statev2\.sqlite(\..*)?(-wal|-shm|-journal)?$"),
    re.compile(r"^userdata/state\.sqlite(\..*)?(-wal|-shm|-journal)?$"),
    re.compile(r"^userdata/server-owner\.sqlite(-wal|-shm|-journal)?$"),
    re.compile(r"^caches/acp-auth-[0-9a-f]{64}\.json$"),
    re.compile(r"^caches/antigravity(_[^/]+)?\.json$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/(antigravity-oauth-token|jetski-standalone-oauth-token|settings\.json|jetski_state\.pbtxt)$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/cache/acp-auth-state\.json$"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/antigravity-acp/(log|crashes|builtin|bin)(/|$)"),
    re.compile(r"^userdata/providers/antigravity/[^/]+/usage-home/\.gemini/antigravity-cli/(antigravity-oauth-token|jetski-standalone-oauth-token|settings\.json|jetski_state\.pbtxt)$"),
)
EXCLUDED_SUFFIXES = (
    "-wal",
    "-shm",
    "-journal",
    ".log",
    ".pid",
    ".sock",
    ".lock",
    ".enc",
    ".sqlite",
    ".sqlite3",
    ".tmp",
)
EXCLUDED_BASENAMES = {
    "auth.json",
    "credentials.json",
    ".DS_Store",
}

def normalize(name):
    if not name or name.startswith("/") or name.startswith("./") or "\\" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)

def is_excluded(rel):
    parts = rel.split("/")
    if any(p in EXCLUDED_DIR_NAMES for p in parts[:-1]):
        return True
    for i in range(1, len(parts) + 1):
        prefix = "/".join(parts[:i])
        if prefix in EXCLUDED_DIRS:
            return True
    if rel in EXCLUDED_FILES:
        return True
    if any(p.match(rel) for p in EXCLUDED_PATTERNS):
        return True
    base = parts[-1]
    base_l = base.lower()
    if base in EXCLUDED_BASENAMES or base.startswith("Singleton"):
        return True
    if "oauth-token" in base_l:
        return True
    if base_l.endswith(EXCLUDED_SUFFIXES):
        return True
    if ".sqlite-" in base_l or ".sqlite3-" in base_l:
        return True
    return False

stage = tempfile.mkdtemp(prefix="t3-dot-t3-stage-", dir="/tmp")
try:
    os.makedirs(t3_root, exist_ok=True)
    root_real = os.path.realpath(t3_root)
    with tarfile.open(archive, "r:") as tf:
        members = tf.getmembers()
        if not members:
            raise ValueError("empty archive")
        total = 0
        expired = 0
        skipped_excl = 0
        validated = []
        for m in members:
            if m.islnk() or m.issym():
                raise ValueError(f"unsafe link tar entry: {m.name}")
            rel = normalize(m.name)
            if rel is None:
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.isdir():
                continue
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            if is_excluded(rel):
                skipped_excl += 1
                continue
            mtime = min(float(m.mtime), now)
            if mtime < cutoff:
                expired += 1
                continue
            if m.size < 0 or m.size > max_member:
                raise ValueError(f"invalid size for tar entry: {m.name} ({m.size} bytes)")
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
            mode = 0o700 if (m.mode & 0o100) else 0o600
            os.chmod(stage_path, mode)
            validated.append((rel, stage_path, mode, mtime))

    restored = 0
    for rel, stage_path, mode, mtime in validated:
        dest = os.path.join(t3_root, rel)
        if os.path.islink(dest):
            continue
        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, exist_ok=True)
        dest_dir_real = os.path.realpath(dest_dir)
        if dest_dir_real != root_real and not dest_dir_real.startswith(root_real + os.sep):
            raise ValueError(f"destination escapes ~/.t3 via symlink: {rel}")
        fd, tmp_dest = tempfile.mkstemp(prefix=".restore-", dir=dest_dir)
        try:
            with os.fdopen(fd, "wb") as dst, open(stage_path, "rb") as src_f:
                shutil.copyfileobj(src_f, dst)
            os.chmod(tmp_dest, mode)
            os.utime(tmp_dest, (mtime, mtime))
            os.replace(tmp_dest, dest)
            restored += 1
        except Exception:
            try:
                os.unlink(tmp_dest)
            except OSError:
                pass
            raise
    print(f"Restored {restored} ~/.t3 file(s) (expired={expired}, skipped_excluded={skipped_excl}, retention={max_age_days}d).")
except Exception as exc:
    print(f"Invalid t3-dot-t3 archive: {exc}")
    sys.exit(1)
finally:
    shutil.rmtree(stage, ignore_errors=True)
EOF
  then
    skip "archive failed validation; discarding candidate"
    rm -f "$tar_tmp"
    return 1
  fi
  rm -f "$tar_tmp"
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

  local cand
  if cand="$(find_candidate "$CACHE_DIR")"; then
    if try_restore "$cand"; then
      log "restored ~/.t3 extras from cache"
      return 0
    fi
    rm -f "$cand"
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
    dl_dir="$(mktemp -d /tmp/t3-dot-t3-dl-XXXXXX)" || { skip "mktemp failed"; return 0; }
    if gh run download "$id" -n "$ARTIFACT_NAME" -D "$dl_dir" 2>/dev/null; then
      if cand="$(find_candidate "$dl_dir")"; then
        chmod 600 "$cand" 2>/dev/null || true
        if try_restore "$cand"; then
          cp "$cand" "$CACHE_DIR/$(basename "$cand")" 2>/dev/null || true
          chmod 600 "$CACHE_DIR/$(basename "$cand")" 2>/dev/null || true
          log "restored $ARTIFACT_NAME from prior run $id"
          rm -rf "$dl_dir"
          return 0
        fi
        skip "prior run $id $ARTIFACT_NAME unusable; trying older run"
      fi
    fi
    rm -rf "$dl_dir"
  done
  log "no usable $ARTIFACT_NAME backup found; continuing clean."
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
