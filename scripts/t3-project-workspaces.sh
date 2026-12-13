#!/usr/bin/env bash
# t3-project-workspaces.sh — carry T3 project workspace roots forward across
# the ephemeral remote-t3 runner, so a chained run never shows
# "Workspace folder missing" and uncommitted work in those roots survives.
#
# remote-t3 only recreates the tubelens checkout ($GITHUB_WORKSPACE) and the
# ~/.t3/worktrees/tubelens/t3code-* worktrees. Projects added by the user as
# separate repos under the runner's work root (e.g. /home/runner/work/<repo>)
# and local-only roots (~/.t3/scratch, ~/.t3/projects/<name>) are not
# recreated, yet statev2.sqlite still lists them.
#
# Usage:
#   scripts/t3-project-workspaces.sh backup
#     Snapshot each extra project repo's origin URL + a secret-excluded diff
#     of its uncommitted work into $GITHUB_WORKSPACE/.t3-projects (carried by
#     the t3-work cache and t3-state artifact).
#   scripts/t3-project-workspaces.sh restore
#     Clone a missing project root back from its recorded origin, re-apply its
#     saved diff, and `mkdir -p` any other local-only root listed in
#     statev2.sqlite. Runs before `t3 serve`.
#
# Environment:
#   GITHUB_WORKSPACE  required; the tubelens checkout.
#   GH_TOKEN          optional; only used for cloning private repos, passed as
#                     a one-shot http.extraheader (never written to a remote).
#   T3_STATE_DB       optional; defaults to ~/.t3/userdata/statev2.sqlite.
#
# Fail-open: every failure is logged and skipped; the script exits 0 so it can
# never block `t3 serve` or the end-of-run save.
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-project-workspaces: GITHUB_WORKSPACE not set; skipping." >&2
  exit 0
fi

STATE_DB="${T3_STATE_DB:-$HOME/.t3/userdata/statev2.sqlite}"
OUT="$GITHUB_WORKSPACE/.t3-projects"
MAIN_REPO_PARENT="$(dirname "$GITHUB_WORKSPACE")"
WORK_ROOT="$(dirname "$MAIN_REPO_PARENT")"

# Never persist secrets or regenerable build output (mirrors the work.patch
# and worktree-backup exclusions).
EXCL=(
  ':!.env' ':!.env.*' ':!*.pem' ':!*.key'
  ':!settings.json' ':!server-runtime.json' ':!caches/opencode.json'
  ':!*.sqlite' ':!*.sqlite-wal' ':!*.sqlite-shm' ':!*.enc'
  ':!node_modules' ':!.next' ':!dist' ':!build' ':!target' ':!.gradle'
  ':!vendor' ':!.t3-projects'
)

log() { echo "t3-project-workspaces: $*"; }
skip() { echo "t3-project-workspaces: $* (continuing)"; }

valid_name() {
  case "$1" in
    ""|.|..|_*|*/*|*[!A-Za-z0-9._-]*) return 1 ;;
    *) return 0 ;;
  esac
}

strip_creds() {
  printf '%s' "$1" | sed -E 's#(https?://)[^/@]+@#\1#'
}

git_auth_args() {
  GIT_AUTH=()
  if [ -n "${GH_TOKEN:-}" ]; then
    local hdr
    hdr="$(printf 'x-access-token:%s' "$GH_TOKEN" | base64 -w0 2>/dev/null \
      || printf 'x-access-token:%s' "$GH_TOKEN" | base64 | tr -d '\n')"
    GIT_AUTH=(-c "http.https://github.com/.extraheader=AUTHORIZATION: basic $hdr")
  fi
}

do_backup() {
  rm -rf "$OUT"
  if ! mkdir -p "$OUT"; then
    skip "could not create $OUT"
    return 0
  fi
  : > "$OUT/manifest.tsv"
  if [ ! -d "$WORK_ROOT" ]; then
    skip "no work root $WORK_ROOT"
    return 0
  fi

  local dir name remote branch clean_remote
  shopt -s nullglob
  for dir in "$WORK_ROOT"/*; do
    [ -d "$dir" ] || continue
    name="$(basename "$dir")"
    # Skip the repo dir that holds the main checkout and runner-internal dirs;
    # the main checkout is handled by work.patch / worktree backups.
    [ "$dir" = "$MAIN_REPO_PARENT" ] && continue
    valid_name "$name" || continue
    git -C "$dir" rev-parse --is-inside-work-tree >/dev/null 2>&1 || continue
    remote="$(git -C "$dir" remote get-url origin 2>/dev/null || true)"
    if [ -z "$remote" ]; then
      skip "$name has no origin remote"
      continue
    fi
    branch="$(git -C "$dir" rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
    [ "$branch" = "HEAD" ] && branch=""
    clean_remote="$(strip_creds "$remote")"
    # Record every repo so restore recreates the folder even with no diff.
    printf '%s\t%s\t%s\n' "$name" "$clean_remote" "$branch" >> "$OUT/manifest.tsv"
    git -C "$dir" add -N . >/dev/null 2>&1 || true
    if git -C "$dir" diff --binary -- . "${EXCL[@]}" > "$OUT/$name.patch" 2>/dev/null; then
      if [ -s "$OUT/$name.patch" ]; then
        log "saved uncommitted diff for $name ($(wc -c < "$OUT/$name.patch" | tr -d ' ') bytes)"
      else
        rm -f "$OUT/$name.patch"
      fi
    else
      skip "diff failed for $name"
      rm -f "$OUT/$name.patch"
    fi
  done
  shopt -u nullglob
  log "backup complete ($(wc -l < "$OUT/manifest.tsv" | tr -d ' ') repo(s) recorded)"
}

do_restore() {
  local man="$OUT/manifest.tsv" name remote branch root patch did_clone
  git_auth_args

  if [ -s "$man" ]; then
    while IFS=$'\t' read -r name remote branch; do
      [ -n "${name:-}" ] || continue
      if ! valid_name "$name"; then
        skip "unsafe project name '$name'"
        continue
      fi
      if [ -z "${remote:-}" ]; then
        skip "$name has no recorded remote"
        continue
      fi
      root="$WORK_ROOT/$name"
      did_clone=0
      if [ ! -e "$root" ]; then
        did_clone=1
      elif [ -d "$root" ] && [ -z "$(ls -A "$root" 2>/dev/null)" ]; then
        did_clone=1
      fi

      if [ "$did_clone" = 0 ]; then
        log "$name workspace already present at $root"
        continue
      fi

      if git "${GIT_AUTH[@]}" clone "$remote" "$root" >/dev/null 2>&1; then
        log "recreated $root from $remote"
      else
        skip "clone failed for $remote; creating empty folder"
        mkdir -p "$root" 2>/dev/null || true
        continue
      fi

      if [ -n "${branch:-}" ] \
        && git -C "$root" rev-parse --verify --quiet "refs/remotes/origin/$branch" >/dev/null 2>&1; then
        git -C "$root" checkout --quiet "$branch" 2>/dev/null || true
      fi

      patch="$OUT/$name.patch"
      if [ -s "$patch" ] && git -C "$root" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
        if git -C "$root" apply --3way "$patch" 2>/dev/null \
          || git -C "$root" apply "$patch" 2>/dev/null; then
          log "restored uncommitted work in $name"
        else
          skip "could not re-apply saved diff for $name"
        fi
      fi
    done < "$man"
  else
    log "no manifest at $man; skipping repo recreation"
  fi

  # Create any remaining local-only root (scratch/temp, or a repo whose origin
  # was unavailable) so T3 never reports "Workspace folder missing". Only
  # touch roots that live under this runner's work root or $HOME.
  if [ -s "$STATE_DB" ] && command -v sqlite3 >/dev/null 2>&1; then
    local root
    while IFS= read -r root; do
      [ -n "$root" ] || continue
      [ -e "$root" ] && continue
      case "$root" in
        "$WORK_ROOT"/*|"$HOME"/*) ;;
        *) skip "ignoring out-of-scope workspace root $root"; continue ;;
      esac
      if mkdir -p "$root" 2>/dev/null; then
        log "created missing workspace folder $root"
      else
        skip "could not create $root"
      fi
    done < <(sqlite3 "$STATE_DB" \
      "SELECT workspace_root FROM projection_projects WHERE deleted_at IS NULL;" \
      2>/dev/null || true)
  fi
}

case "$MODE" in
  backup) do_backup ;;
  restore) do_restore ;;
  *)
    echo "usage: $0 {backup|restore}" >&2
    exit 2
    ;;
esac
exit 0
