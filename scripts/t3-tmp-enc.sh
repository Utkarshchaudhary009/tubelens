#!/usr/bin/env bash
# t3-tmp-enc.sh — persist user-owned files in /tmp across ephemeral remote-t3
# restarts, encrypted at rest, with rolling age-based retention (default 5 days).
#
# Only regular files owned by the current UID are archived. System dirs,
# active runtime/browser/audio temp dirs, auth tokens, handoff markers, logs,
# PIDs, sockets, locks, WAL/SHM/journal files, and backup temp dirs are
# excluded.
#
# Compression (zstd -3, fallback gzip -3) runs BEFORE openssl aes-256-cbc
# -pbkdf2 encryption using TUNNEL_UPDATE_TOKEN.
#
# File mtimes are preserved in the archive and restored via os.utime so the
# 5-day TTL advances accurately across ephemeral 5h runner restarts. Files
# older than T3_TMP_MAX_AGE_DAYS are deleted during backup and skipped during
# both backup and restore.
#
# Usage:
#   scripts/t3-tmp-enc.sh backup
#     Prunes expired user-owned non-excluded files in $T3_TMP_ROOT (default
#     /tmp), packages eligible files, compresses + encrypts ->
#       $GITHUB_WORKSPACE/.t3-tmp-restore/t3-tmp.tar.<ext>.enc
#     Writes have=1 and artifact_path=<path> to $GITHUB_OUTPUT when set.
#   scripts/t3-tmp-enc.sh restore
#     Decrypts + decompresses + allowlist-validates (cache first, prior-run
#     t3-tmp-enc artifact fallback), skips expired/excluded entries, and
#     atomically installs back under $T3_TMP_ROOT preserving mtimes. Fail-open
#     (always exits 0 on restore).
#
# Environment:
#   GITHUB_WORKSPACE     required.
#   TUNNEL_UPDATE_TOKEN  openssl passphrase; missing = skip (never plaintext).
#   GH_TOKEN             used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID        skipped during prior-run artifact fallback.
#   T3_TMP_ROOT          optional override (default /tmp).
#   T3_TMP_MAX_AGE_DAYS  retention window in days (default 5, min 1).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-tmp-enc: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

ARCHIVE_BASE="t3-tmp.tar"
ARTIFACT_NAME="t3-tmp-enc"
CACHE_DIR="$GITHUB_WORKSPACE/.t3-tmp-restore"
TMP_ROOT="${T3_TMP_ROOT:-/tmp}"
MAX_AGE_DAYS="${T3_TMP_MAX_AGE_DAYS:-5}"
case "$MAX_AGE_DAYS" in
  ''|*[!0-9]*) MAX_AGE_DAYS=5 ;;
esac
if [ "$MAX_AGE_DAYS" -lt 1 ]; then
  MAX_AGE_DAYS=1
fi
MAX_MEMBER_BYTES=$((64 * 1024 * 1024))
MAX_TOTAL_BYTES=$((256 * 1024 * 1024))

log() { echo "t3-tmp-enc: $*"; }
skip() { echo "t3-tmp-enc: $* (continuing)"; }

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

  if [ ! -d "$TMP_ROOT" ] || [ -L "$TMP_ROOT" ]; then
    log "no $TMP_ROOT directory to back up; skipping."
    return 0
  fi

  local tar_tmp comp enc_tmp ext out_path raw_bytes enc_bytes rc
  tar_tmp="$(mktemp /tmp/t3-tmp-save-XXXXXX.tar)" || { skip "mktemp failed"; return 0; }
  rm -f "$tar_tmp"

  rc=0
  python3 - "$TMP_ROOT" "$tar_tmp" "$MAX_AGE_DAYS" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF' || rc=$?
import os, stat, sys, tarfile, time

tmp_root, archive = sys.argv[1], sys.argv[2]
max_age_days = int(sys.argv[3])
max_member = int(sys.argv[4])
max_total = int(sys.argv[5])

now = time.time()
cutoff = now - (max_age_days * 86400)
uid = os.getuid()

EXCLUDED_TOP_EXACT = {
    ".ICE-unix",
    ".X11-unix",
    ".XIM-unix",
    ".font-unix",
    "snap-private-tmp",
    "t3.pid",
    "t3.log",
    "t3-handoff-ready.txt",
    "t3-handoff-ready.enc",
    "agent-browser-doctor.log",
    "audiocpp-gguf",
    "my-browser",
    "node-compile-cache",
    "t3code-provider-updates",
}
EXCLUDED_TOP_PREFIXES = (
    "systemd-private-",
    "clr-debug-pipe-",
    "dotnet-diagnostic-",
    "effect-proxy-",
    "t3-token-",
    "t3-sqlite-",
    "t3-wt-",
    "t3-state-",
    "t3-dot-t3-",
    "t3-tmp-",
    "t3code-auth-",
    "t3code-dl-",
    "t3code-review-indexes-",
    "global-opencode-",
    "browser-profiles-",
    "browser-sqlite-",
    "antigravity-",
    "codex-",
    "qoder-",
    "t3-cli-prewarm-",
    "blood-install-",
    "steal-cli-",
    "audio-cpp.",
    "agent-browser-chrome-",
    "com.google.Chrome.",
    "v8-compile-cache-",
    ".bun-",
)
EXCLUDED_DIR_NAMES = {
    "node_modules",
}
EXCLUDED_SUFFIXES = (
    "-wal",
    "-shm",
    "-journal",
    ".log",
    ".pid",
    ".sock",
    ".lock",
    ".enc",
)

def is_excluded_top(name):
    if name in EXCLUDED_TOP_EXACT:
        return True
    return any(name.startswith(p) for p in EXCLUDED_TOP_PREFIXES)

def is_excluded_file(rel):
    parts = rel.split("/")
    if is_excluded_top(parts[0]):
        return True
    if any(p in EXCLUDED_DIR_NAMES for p in parts[:-1]):
        return True
    base = parts[-1]
    base_l = base.lower()
    if "oauth-token" in base_l:
        return True
    if base_l.endswith(EXCLUDED_SUFFIXES):
        return True
    return False

root_real = os.path.realpath(tmp_root)
expired_files = 0
expired_dirs = 0
skipped_oversized = 0
total = 0
added = 0
candidate_empty_dirs = []
entries = []

for top in sorted(os.listdir(tmp_root)):
    if is_excluded_top(top):
        continue
    top_full = os.path.join(tmp_root, top)
    try:
        top_st = os.lstat(top_full)
    except OSError:
        continue
    if top_st.st_uid != uid or stat.S_ISLNK(top_st.st_mode):
        continue
    if stat.S_ISREG(top_st.st_mode):
        if is_excluded_file(top):
            continue
        if top_st.st_mtime < cutoff:
            try:
                os.unlink(top_full)
                expired_files += 1
            except OSError:
                pass
            continue
        if top_st.st_size > max_member:
            print(f"Skipping oversized /tmp file: {top} ({top_st.st_size} bytes)")
            skipped_oversized += 1
            continue
        entries.append((top, top_full, top_st))
        continue
    if not stat.S_ISDIR(top_st.st_mode):
        continue

    candidate_empty_dirs.append((0, top_full, top_st.st_mtime))
    for dirpath, dirnames, filenames in os.walk(top_full, topdown=True, followlinks=False):
        rel_dir = os.path.relpath(dirpath, tmp_root).replace(os.sep, "/")
        kept_dirs = []
        for d in sorted(dirnames):
            full_d = os.path.join(dirpath, d)
            try:
                ds = os.lstat(full_d)
            except OSError:
                continue
            if ds.st_uid != uid or stat.S_ISLNK(ds.st_mode) or d in EXCLUDED_DIR_NAMES:
                continue
            kept_dirs.append(d)
            candidate_empty_dirs.append((f"{rel_dir}/{d}".count("/"), full_d, ds.st_mtime))
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            rel = f"{rel_dir}/{fn}"
            if is_excluded_file(rel):
                continue
            full = os.path.join(dirpath, fn)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if st.st_uid != uid or not stat.S_ISREG(st.st_mode):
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
                print(f"Skipping oversized /tmp file: {rel} ({st.st_size} bytes)")
                skipped_oversized += 1
                continue
            entries.append((rel, full, st))

# Remove directories that are now empty and were older than cutoff before pruning
# (unlinking an expired child bumps parent mtime, so use the snapshotted mtime).
for _, full_d, orig_mtime in sorted(candidate_empty_dirs, reverse=True):
    try:
        if orig_mtime < cutoff:
            os.rmdir(full_d)
            expired_dirs += 1
    except OSError:
        pass

if not entries:
    print(f"No eligible /tmp files to back up (pruned {expired_files} expired file(s), {expired_dirs} empty dir(s)).")
    sys.exit(2)

with tarfile.open(archive, "w") as tf:
    for rel, full, orig_st in entries:
        try:
            st = os.lstat(full)
            if st.st_uid != uid or not stat.S_ISREG(st.st_mode):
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
            with open(full, "rb") as src_f:
                tf.addfile(ti, src_f)
            total += st.st_size
            added += 1
        except OSError:
            continue

if added == 0:
    print(f"No readable /tmp files packaged (pruned {expired_files} expired file(s)).")
    try:
        os.unlink(archive)
    except OSError:
        pass
    sys.exit(2)

print(
    f"Packaged {added} /tmp file(s) ({total} bytes uncompressed; "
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
    comp="$(mktemp /tmp/t3-tmp-comp-XXXXXX.zst)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! zstd -3 -T0 -q -f -o "$comp" "$tar_tmp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$tar_tmp" "$comp"
      skip "zstd compression failed"
      return 0
    fi
  elif command -v gzip >/dev/null 2>&1; then
    ext="gz"
    comp="$(mktemp /tmp/t3-tmp-comp-XXXXXX.gz)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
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

  enc_tmp="$(mktemp /tmp/t3-tmp-enc-XXXXXX.enc)" || { rm -f "$comp"; skip "mktemp failed"; return 0; }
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
  log "backed up /tmp ($raw_bytes B raw -> $enc_bytes B encrypted ${ext:-raw}, retention=${MAX_AGE_DAYS}d) -> $out_path"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "have=1" >> "$GITHUB_OUTPUT"
    echo "artifact_path=$out_path" >> "$GITHUB_OUTPUT"
  fi
  return 0
}

try_restore() {
  local enc="$1" dec tar_tmp
  [ -s "$enc" ] || return 1
  dec="$(mktemp /tmp/t3-tmp-dec-XXXXXX)" || { skip "mktemp failed"; return 1; }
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
      tar_tmp="$(mktemp /tmp/t3-tmp-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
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
      tar_tmp="$(mktemp /tmp/t3-tmp-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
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

  if ! python3 - "$tar_tmp" "$TMP_ROOT" "$MAX_AGE_DAYS" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import os, shutil, stat, sys, tarfile, tempfile, time

archive, tmp_root = sys.argv[1], sys.argv[2]
max_age_days = int(sys.argv[3])
max_member = int(sys.argv[4])
max_total = int(sys.argv[5])

now = time.time()
cutoff = now - (max_age_days * 86400)

EXCLUDED_TOP_EXACT = {
    ".ICE-unix",
    ".X11-unix",
    ".XIM-unix",
    ".font-unix",
    "snap-private-tmp",
    "t3.pid",
    "t3.log",
    "t3-handoff-ready.txt",
    "t3-handoff-ready.enc",
    "agent-browser-doctor.log",
    "audiocpp-gguf",
    "my-browser",
    "node-compile-cache",
    "t3code-provider-updates",
}
EXCLUDED_TOP_PREFIXES = (
    "systemd-private-",
    "clr-debug-pipe-",
    "dotnet-diagnostic-",
    "effect-proxy-",
    "t3-token-",
    "t3-sqlite-",
    "t3-wt-",
    "t3-state-",
    "t3-dot-t3-",
    "t3-tmp-",
    "t3code-auth-",
    "t3code-dl-",
    "t3code-review-indexes-",
    "global-opencode-",
    "browser-profiles-",
    "browser-sqlite-",
    "antigravity-",
    "codex-",
    "qoder-",
    "t3-cli-prewarm-",
    "blood-install-",
    "steal-cli-",
    "audio-cpp.",
    "agent-browser-chrome-",
    "com.google.Chrome.",
    "v8-compile-cache-",
    ".bun-",
)
EXCLUDED_DIR_NAMES = {
    "node_modules",
}
EXCLUDED_SUFFIXES = (
    "-wal",
    "-shm",
    "-journal",
    ".log",
    ".pid",
    ".sock",
    ".lock",
    ".enc",
)

def normalize(name):
    if not name or name.startswith("/") or name.startswith("./") or "\\" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return "/".join(parts)

def is_excluded(rel):
    parts = rel.split("/")
    top = parts[0]
    if top in EXCLUDED_TOP_EXACT or any(top.startswith(p) for p in EXCLUDED_TOP_PREFIXES):
        return True
    if any(p in EXCLUDED_DIR_NAMES for p in parts[:-1]):
        return True
    base_l = parts[-1].lower()
    if "oauth-token" in base_l or base_l.endswith(EXCLUDED_SUFFIXES):
        return True
    return False

stage = tempfile.mkdtemp(prefix="t3-tmp-stage-", dir="/tmp")
try:
    os.makedirs(tmp_root, exist_ok=True)
    root_real = os.path.realpath(tmp_root)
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
        dest = os.path.join(tmp_root, rel)
        if os.path.islink(dest):
            continue
        dest_dir = os.path.dirname(dest)
        os.makedirs(dest_dir, exist_ok=True)
        dest_dir_real = os.path.realpath(dest_dir)
        if dest_dir_real != root_real and not dest_dir_real.startswith(root_real + os.sep):
            raise ValueError(f"destination escapes /tmp via symlink: {rel}")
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
    print(f"Restored {restored} /tmp file(s) (expired={expired}, skipped_excluded={skipped_excl}, retention={max_age_days}d).")
except Exception as exc:
    print(f"Invalid t3-tmp archive: {exc}")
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
      log "restored /tmp from cache"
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
    dl_dir="$(mktemp -d /tmp/t3-tmp-dl-XXXXXX)" || { skip "mktemp failed"; return 0; }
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
