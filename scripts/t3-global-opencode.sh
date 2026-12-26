#!/usr/bin/env bash
# t3-global-opencode.sh — carry GLOBAL OpenCode config across the ephemeral
# remote-t3 runner, so ~/.config/opencode (the user's global AGENTS.md, skills,
# agents, commands, config) survives the 5h self-chain instead of resetting to
# empty on every fresh runner.
#
# Why this exists: the repo's AGENTS.md and .opencode/skills/ are versioned and
# always restored by checkout/work.patch. But edits made through T3 to the
# GLOBAL config (~/.config/opencode/AGENTS.md, ~/.config/opencode/skills/*)
# live outside the checkout and were silently lost every run — the same class
# of bug already fixed for statev2.sqlite, Antigravity auth, and extra project
# workspaces.
#
# Usage:
#   scripts/t3-global-opencode.sh backup
#     Tar the allowlisted global files (see PATHS) and encrypt with the
#     TUNNEL_UPDATE_TOKEN openssl passphrase (same key as the sqlite and
#     antigravity backups; rotating it invalidates older backups — fail-open)
#     -> $GITHUB_WORKSPACE/.global-opencode-restore/global-opencode.tar.enc
#     + $GITHUB_WORKSPACE/global-opencode.tar.enc (artifact copy).
#     Writes artifact_have=1 / cache_have=1 to $GITHUB_OUTPUT when set.
#   scripts/t3-global-opencode.sh restore
#     Decrypt + allowlist-validate (rejects path traversal, absolute paths,
#     symlinks, non-files, oversized members) and atomically install each file
#     back under $HOME/.config/opencode. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE       required.
#   HOME                   source/destination root (overridable for tests).
#   TUNNEL_UPDATE_TOKEN    openssl passphrase; missing openssl/token = skip.
#
# Fail-open: never persists plaintext, never passwords/secrets (auth.json is
# excluded — credentials live in ~/.local/share/opencode/auth.json and are
# carried by the sqlite/opencode caches, not here), and always exits 0 except
# backup exiting 2 when there is nothing to save (run-level guards handle it).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-global-opencode: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

# Only these global trees are carried. Everything else under
# ~/.config/opencode is regenerated or credential-bearing and stays behind:
# node_modules, package*.json (recreated by `npm install -g opencode-ai`),
# auth.json, .gitignore noise.
PATHS=(
  "AGENTS.md"
  "CLAUDE.md"
  "opencode.json"
  "opencode.jsonc"
  "skills"
  "agents"
  "agent"
  "commands"
  "command"
)

ENC_NAME="global-opencode.tar.enc"
CACHE_DIR="$GITHUB_WORKSPACE/.global-opencode-restore"
CACHE_ENC="$CACHE_DIR/$ENC_NAME"
ART_ENC="$GITHUB_WORKSPACE/$ENC_NAME"
GLOBAL_DIR="$HOME/.config/opencode"
MAX_MEMBER_BYTES=$((10 * 1024 * 1024))
MAX_TOTAL_BYTES=$((50 * 1024 * 1024))

log() { echo "t3-global-opencode: $*"; }
skip() { echo "t3-global-opencode: $* (continuing)"; }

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
  have_enc_tools || return 0
  umask 077
  [ -d "$GLOBAL_DIR" ] || { log "no $GLOBAL_DIR; nothing to back up"; return 2; }

  # Never package secrets, deps, or VCS state even if they appear inside a
  # carried tree (e.g. a skill that vendors node_modules or .git).
  local present=() p
  for p in "${PATHS[@]}"; do
    [ -e "$GLOBAL_DIR/$p" ] || [ -L "$GLOBAL_DIR/$p" ] || continue
    present+=("$p")
  done
  if [ "${#present[@]}" -eq 0 ]; then
    log "no allowlisted global config under $GLOBAL_DIR; nothing to back up"
    return 2
  fi

  rm -f "$ART_ENC" "$CACHE_ENC"
  local tmp
  tmp="$(mktemp /tmp/global-opencode-XXXXXX.tar.gz 2>/dev/null || echo /tmp/global-opencode.tar.gz)"
  rm -f "$tmp"
  # Build the member list from regular files only (`find -H` dereferences
  # top-level symlinks such as ~/.config/opencode/skills -> ~/.agents/skills
  # without following nested symlinks inside a skill, and omitting dir entries
  # ensures GNU tar never emits a symlink entry for `skills` itself). The
  # restore-side allowlist still rejects links defensively and creates parents.
  local list="$tmp.list"
  rm -f "$list"
  if ! (cd "$GLOBAL_DIR" && find -H "${present[@]}" -type f -print0 \
      | grep -zvE '(^|/)(auth\.json|node_modules|\.git)(/|$)|(^|/)[^/]*\.enc$|~$' > "$list" 2>/dev/null); then
    skip "could not list global config files; skipping backup (fail-open)"
    rm -f "$tmp" "$list"
    return 0
  fi
  if [ ! -s "$list" ]; then
    log "no regular files under allowlisted global config; nothing to back up"
    rm -f "$tmp" "$list"
    return 2
  fi
  if ! tar -czf "$tmp" -C "$GLOBAL_DIR" --no-recursion --null -T "$list" 2>/dev/null; then
    skip "tar failed; skipping backup (fail-open)"
    rm -f "$tmp" "$list"
    return 0
  fi
  rm -f "$list"
  if [ ! -s "$tmp" ]; then
    log "empty archive; nothing to back up"
    rm -f "$tmp"
    return 2
  fi
  if ! openssl enc -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$tmp" -out "$ART_ENC" 2>/dev/null || [ ! -s "$ART_ENC" ]; then
    skip "openssl encrypt failed; skipping backup (fail-open)"
    rm -f "$tmp" "$ART_ENC"
    return 0
  fi
  rm -f "$tmp"
  chmod 600 "$ART_ENC" 2>/dev/null || true
  log "encrypted global opencode config -> $ART_ENC"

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
  tmp="$(mktemp /tmp/global-opencode-restore-XXXXXX.tar.gz 2>/dev/null || echo /tmp/global-opencode-restore.tar.gz)"
  rm -f "$tmp"
  if ! openssl enc -d -aes-256-cbc -pbkdf2 -pass env:TUNNEL_UPDATE_TOKEN \
      -in "$enc" -out "$tmp" 2>/dev/null || [ ! -s "$tmp" ]; then
    skip "decrypt failed (wrong token or corrupt backup); skipping candidate"
    rm -f "$tmp"
    return 1
  fi
  if ! mkdir -p "$GLOBAL_DIR" 2>/dev/null; then
    skip "could not create $GLOBAL_DIR"
    rm -f "$tmp"
    return 1
  fi
  if ! python3 - "$tmp" "$GLOBAL_DIR" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import os, shutil, stat, sys, tarfile, tempfile

archive, global_dir, max_member, max_total = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
allowed_files = {"AGENTS.md", "CLAUDE.md", "opencode.json", "opencode.jsonc"}
allowed_dirs = ("skills/", "agents/", "agent/", "commands/", "command/")
excluded = {"auth.json", "node_modules", ".git"}

def member_ok(name):
    if name.startswith("/") or name.startswith("./") or ".." in name.split("/"):
        return False
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p in excluded for p in parts):
        return False
    rel = "/".join(parts)
    return rel in allowed_files or any(rel.startswith(d) or rel == d.rstrip("/") for d in allowed_dirs)

stage = tempfile.mkdtemp(prefix="global-opencode-stage-", dir="/tmp")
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
            if m.isdir():
                # GNU tar emits dir entries for every directory; they carry
                # no payload, so validate the path and skip (files below
                # create parents anyway).
                if not member_ok(m.name):
                    raise ValueError(f"unexpected tar entry path: {m.name}")
                continue
            if not m.isfile():
                raise ValueError(f"unsafe or non-file tar entry: {m.name}")
            if not member_ok(m.name):
                raise ValueError(f"unexpected tar entry path: {m.name}")
            if m.size > max_member:
                raise ValueError(f"oversized tar entry: {m.name} ({m.size} bytes)")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            rel = "/".join(p for p in m.name.split("/") if p not in ("", "."))
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable tar entry: {m.name}")
            with src:
                payload = src.read()
            stage_path = os.path.join(stage, rel)
            os.makedirs(os.path.dirname(stage_path), mode=0o700, exist_ok=True)
            with open(stage_path, "wb") as dst:
                dst.write(payload)
            os.chmod(stage_path, stat.S_IRUSR | stat.S_IWUSR)
            validated.append((rel, stage_path))

    for rel, stage_path in validated:
        dest = os.path.join(global_dir, rel)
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
    print(f"Invalid global opencode archive: {exc}")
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
  chmod 700 "$GLOBAL_DIR" 2>/dev/null || true
  return 0
}

do_restore() {
  have_enc_tools || return 0
  umask 077
  mkdir -p "$CACHE_DIR" "$GLOBAL_DIR" 2>/dev/null || true

  if [ -s "$CACHE_ENC" ]; then
    if try_restore "$CACHE_ENC"; then
      log "restored global opencode config from cache"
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
    dl_dir="$(mktemp -d /tmp/global-opencode-dl-XXXXXX 2>/dev/null || echo /tmp/global-opencode-dl)"
    if gh run download "$id" -n global-opencode-enc -D "$dl_dir" 2>/dev/null \
      && [ -s "$dl_dir/$ENC_NAME" ]; then
      chmod 600 "$dl_dir/$ENC_NAME" 2>/dev/null || true
      if try_restore "$dl_dir/$ENC_NAME"; then
        cp "$dl_dir/$ENC_NAME" "$CACHE_ENC" 2>/dev/null || true
        chmod 600 "$CACHE_ENC" 2>/dev/null || true
        log "restored global opencode config from prior run $id"
        rm -rf "$dl_dir"
        return 0
      fi
      skip "prior run $id global-opencode-enc failed validation; trying older run"
    fi
    rm -rf "$dl_dir"
  done
  log "no usable global-opencode-enc backup found; starting with fresh global config (fail-open)"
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
