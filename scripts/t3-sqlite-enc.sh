#!/usr/bin/env bash
# t3-sqlite-enc.sh — snapshot, compress, encrypt, and restore T3's live
# SQLite database (statev2.sqlite) across ephemeral remote-t3 runner restarts.
#
# Compression (zstd -3, fallback gzip -3) runs BEFORE openssl encryption so
# ciphertext shrinks ~60-65% with zero data loss (encrypted blobs cannot be
# compressed by GitHub Actions cache/artifact uploaders).
#
# Restore is backward-compatible with legacy uncompressed statev2.sqlite.enc
# backups as well as statev2.sqlite.gz.enc and statev2.sqlite.zst.enc.
#
# Usage:
#   scripts/t3-sqlite-enc.sh backup
#     Snapshots $T3_STATE_DB via `.backup` (python3 fallback), compresses,
#     encrypts with TUNNEL_UPDATE_TOKEN ->
#       $GITHUB_WORKSPACE/.sqlite-restore/statev2.sqlite.<ext>.enc (cache dir)
#     Writes have=1 and artifact_path=<path> to $GITHUB_OUTPUT when set.
#     Never uploads plaintext.
#
#   scripts/t3-sqlite-enc.sh restore
#     Restores from cache dir first, else prior-run t3-sqlite-enc artifact.
#     Decrypts, decompresses, verifies SQLite magic header, removes legacy
#     state.sqlite{,-wal,-shm}, and installs ~/.t3/userdata/statev2.sqlite
#     (mode 0600). Fail-open (always exits 0 on restore).
#
# Environment:
#   GITHUB_WORKSPACE     required.
#   TUNNEL_UPDATE_TOKEN  openssl passphrase; missing = skip (never plaintext).
#   GH_TOKEN             used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID        skipped during prior-run artifact fallback.
#   T3_STATE_DB          optional override (default ~/.t3/userdata/statev2.sqlite).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-sqlite-enc: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

DB_NAME="statev2.sqlite"
DB_PATH="${T3_STATE_DB:-$HOME/.t3/userdata/$DB_NAME}"
CACHE_DIR="$GITHUB_WORKSPACE/.sqlite-restore"
ARTIFACT_NAME="t3-sqlite-enc"

log() { echo "t3-sqlite-enc: $*"; }
skip() { echo "t3-sqlite-enc: $* (continuing)"; }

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

find_candidate() {
  local dir="$1" f
  for f in "$dir/$DB_NAME.zst.enc" "$dir/$DB_NAME.gz.enc" "$dir/$DB_NAME.enc"; do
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

  if [ ! -s "$DB_PATH" ]; then
    log "no $DB_PATH to back up; skipping."
    return 0
  fi

  local snap comp enc_tmp out_name out_path ext raw_bytes enc_bytes
  snap="$(mktemp /tmp/t3-sqlite-snap-XXXXXX.sqlite)" || { skip "mktemp failed"; return 0; }
  rm -f "$snap"

  if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$DB_PATH" ".backup main '$snap'" 2>/dev/null \
      || log "sqlite3 .backup failed; trying python fallback."
  fi
  if [ ! -s "$snap" ] && command -v python3 >/dev/null 2>&1; then
    python3 - "$DB_PATH" "$snap" <<'EOF' 2>/dev/null || log "python sqlite backup failed."
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
src.close()
dst.close()
EOF
  fi
  if [ ! -s "$snap" ]; then
    rm -f "$snap"
    skip "could not snapshot $DB_NAME"
    return 0
  fi
  raw_bytes="$(wc -c < "$snap" | tr -d ' ')"

  if command -v zstd >/dev/null 2>&1; then
    ext="zst"
    comp="$(mktemp /tmp/t3-sqlite-comp-XXXXXX.zst)" || { rm -f "$snap"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! zstd -3 -T0 -q -f -o "$comp" "$snap" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$snap" "$comp"
      skip "zstd compression failed"
      return 0
    fi
  elif command -v gzip >/dev/null 2>&1; then
    ext="gz"
    comp="$(mktemp /tmp/t3-sqlite-comp-XXXXXX.gz)" || { rm -f "$snap"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! gzip -3 -c "$snap" > "$comp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$snap" "$comp"
      skip "gzip compression failed"
      return 0
    fi
  else
    ext=""
    comp="$snap"
    log "neither zstd nor gzip found; encrypting uncompressed snapshot."
  fi
  if [ "$comp" != "$snap" ]; then
    rm -f "$snap"
  fi

  enc_tmp="$(mktemp /tmp/t3-sqlite-enc-XXXXXX.enc)" || { rm -f "$comp"; skip "mktemp failed"; return 0; }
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
  # Clear any older format files in CACHE_DIR so cache save holds only this snapshot.
  rm -f "$CACHE_DIR/$DB_NAME.zst.enc" "$CACHE_DIR/$DB_NAME.gz.enc" "$CACHE_DIR/$DB_NAME.enc"
  if [ -n "$ext" ]; then
    out_name="$DB_NAME.$ext.enc"
  else
    out_name="$DB_NAME.enc"
  fi
  out_path="$CACHE_DIR/$out_name"
  if ! mv -f "$enc_tmp" "$out_path" 2>/dev/null || [ ! -s "$out_path" ]; then
    rm -f "$enc_tmp"
    skip "could not move encrypted snapshot to $out_path"
    return 0
  fi
  chmod 600 "$out_path" 2>/dev/null || true
  enc_bytes="$(wc -c < "$out_path" | tr -d ' ')"
  log "backed up $DB_NAME ($raw_bytes B raw -> $enc_bytes B encrypted ${ext:-raw}) -> $out_path"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "have=1" >> "$GITHUB_OUTPUT"
    echo "artifact_path=$out_path" >> "$GITHUB_OUTPUT"
  fi
  return 0
}

try_restore() {
  local enc="$1" dec db_tmp dest_dir dest
  [ -s "$enc" ] || return 1
  dec="$(mktemp /tmp/t3-sqlite-dec-XXXXXX)" || { skip "mktemp failed"; return 1; }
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
      db_tmp="$(mktemp /tmp/t3-sqlite-raw-XXXXXX.sqlite)" || { rm -f "$dec"; return 1; }
      rm -f "$db_tmp"
      if ! zstd -d -q -f -o "$db_tmp" "$dec" 2>/dev/null || [ ! -s "$db_tmp" ]; then
        rm -f "$dec" "$db_tmp"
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
      db_tmp="$(mktemp /tmp/t3-sqlite-raw-XXXXXX.sqlite)" || { rm -f "$dec"; return 1; }
      rm -f "$db_tmp"
      if ! gzip -d -c "$dec" > "$db_tmp" 2>/dev/null || [ ! -s "$db_tmp" ]; then
        rm -f "$dec" "$db_tmp"
        skip "gzip decompress failed for $(basename "$enc")"
        return 1
      fi
      rm -f "$dec"
      ;;
    *)
      db_tmp="$dec"
      ;;
  esac

  if [ "$(head -c 15 "$db_tmp" 2>/dev/null)" != "SQLite format 3" ]; then
    rm -f "$db_tmp"
    skip "$(basename "$enc") did not decode to a valid SQLite database"
    return 1
  fi

  dest="$DB_PATH"
  dest_dir="$(dirname "$dest")"
  mkdir -p "$dest_dir" 2>/dev/null || { rm -f "$db_tmp"; return 1; }
  rm -f "$dest_dir/state.sqlite" "$dest_dir/state.sqlite-wal" "$dest_dir/state.sqlite-shm"
  rm -f "$dest-wal" "$dest-shm"
  if ! mv -f "$db_tmp" "$dest" 2>/dev/null; then
    cp "$db_tmp" "$dest" 2>/dev/null || { rm -f "$db_tmp"; return 1; }
    rm -f "$db_tmp"
  fi
  chmod 600 "$dest" 2>/dev/null || true
  log "restored $(basename "$enc") -> $dest ($(wc -c < "$dest" | tr -d ' ') bytes)"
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
      return 0
    fi
    rm -f "$cand"
  fi

  if [ -z "${GH_TOKEN:-}" ]; then
    log "no GH_TOKEN; skipping artifact fallback (starting with fresh identity)"
    return 0
  fi

  local ids me id dl_dir
  me="${GITHUB_RUN_ID:-}"
  ids="$(gh run list --workflow remote-t3.yml --limit 10 --json databaseId --jq '.[].databaseId' 2>/dev/null || true)"
  for id in $ids; do
    [ "$id" = "$me" ] && continue
    dl_dir="$(mktemp -d /tmp/t3-sqlite-dl-XXXXXX)" || { skip "mktemp failed"; return 0; }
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
  log "no usable $DB_NAME backup found; starting with fresh identity."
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
