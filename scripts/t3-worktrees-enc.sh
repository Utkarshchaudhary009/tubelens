#!/usr/bin/env bash
# t3-worktrees-enc.sh — compress, encrypt, and restore T3 worktrees across
# ephemeral remote-t3 restarts without pushing backup/* branches to origin.
#
# Never deletes any worktree: T3 Code's own storageCleanup manages worktree
# lifecycle. This script only snapshots live worktrees under ~/.t3/worktrees
# (all repos, all directory names including t3-* and legacy t3code-*) using:
#   - manifest.json (repo, worktree dir, main repo path, origin URL, branch, head)
#   - unpushed.bundle (only commits on HEAD not reachable from origin/*)
#   - staged.patch + unstaged.patch (binary-safe, secret/build excluded)
#   - untracked.tar (untracked unignored files, secret/build excluded)
#
# Archives are compressed with zstd -3 (fallback gzip -3) BEFORE openssl
# aes-256-cbc -pbkdf2 encryption using TUNNEL_UPDATE_TOKEN.
#
# Usage:
#   scripts/t3-worktrees-enc.sh backup
#     Packages all live git worktrees under $T3_WORKTREES_ROOT (default
#     ~/.t3/worktrees), compresses + encrypts ->
#       $GITHUB_WORKSPACE/.worktrees-restore/t3-worktrees.tar.<ext>.enc
#     Writes have=1 and artifact_path=<path> to $GITHUB_OUTPUT when set.
#     Skips (preserving any prior backup) when no live worktrees exist.
#
#   scripts/t3-worktrees-enc.sh restore
#     Decrypts + decompresses + allowlist-validates (cache first, prior-run
#     t3-worktrees-enc artifact fallback), recreates each missing worktree at
#     its exact original path, applies unpushed commits, staged/unstaged
#     patches, and untracked files. Runs AFTER t3-project-workspaces.sh restore
#     and BEFORE `t3 serve`. Fail-open (always exits 0 on restore).
#
# Environment:
#   GITHUB_WORKSPACE     required.
#   TUNNEL_UPDATE_TOKEN  openssl passphrase; missing = skip (never plaintext).
#   GH_TOKEN             used for prior-run artifact fallback on restore.
#   GITHUB_RUN_ID        skipped during prior-run artifact fallback.
#   T3_WORKTREES_ROOT    optional override (default ~/.t3/worktrees).
set -u

MODE="${1:-}"
if [ -z "${GITHUB_WORKSPACE:-}" ]; then
  echo "t3-worktrees-enc: GITHUB_WORKSPACE not set; skipping."
  exit 0
fi

WT_ROOT="${T3_WORKTREES_ROOT:-$HOME/.t3/worktrees}"
CACHE_DIR="$GITHUB_WORKSPACE/.worktrees-restore"
BASE_NAME="t3-worktrees.tar"
ARTIFACT_NAME="t3-worktrees-enc"
MAIN_REPO_PARENT="$(dirname "$GITHUB_WORKSPACE")"
WORK_ROOT="$(dirname "$MAIN_REPO_PARENT")"
MAX_MEMBER_BYTES=$((50 * 1024 * 1024))
MAX_TOTAL_BYTES=$((200 * 1024 * 1024))

log() { echo "t3-worktrees-enc: $*"; }
skip() { echo "t3-worktrees-enc: $* (continuing)"; }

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
  for f in "$dir/$BASE_NAME.zst.enc" "$dir/$BASE_NAME.gz.enc" "$dir/$BASE_NAME.enc"; do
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

  if [ ! -d "$WT_ROOT" ]; then
    log "no worktrees root at $WT_ROOT; skipping."
    return 0
  fi

  local stage tar_tmp comp enc_tmp ext out_path count
  stage="$(mktemp -d /tmp/t3-wt-stage-XXXXXX)" || { skip "mktemp failed"; return 0; }
  tar_tmp="$(mktemp /tmp/t3-wt-tar-XXXXXX.tar)" || { rm -rf "$stage"; skip "mktemp failed"; return 0; }
  rm -f "$tar_tmp"

  count="$(python3 - "$WT_ROOT" "$stage" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import io, json, os, re, subprocess, sys, tarfile

wt_root, stage, max_member, max_total = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])

EXCL_PATHSPECS = [
    ":(exclude).env", ":(exclude).env.*", ":(exclude)*.pem", ":(exclude)*.key",
    ":(exclude)settings.json", ":(exclude)server-runtime.json", ":(exclude)caches/opencode.json",
    ":(exclude)*.sqlite", ":(exclude)*.sqlite-wal", ":(exclude)*.sqlite-shm", ":(exclude)*.enc",
    ":(exclude)node_modules", ":(exclude).next", ":(exclude)dist", ":(exclude)build", ":(exclude)target",
    ":(exclude).gradle", ":(exclude)vendor", ":(exclude).t3-projects", ":(exclude)__pycache__", ":(exclude)*.pyc",
]

EXCL_PARTS = {"node_modules", ".next", "dist", "build", "target", ".gradle", "vendor", ".t3-projects", "__pycache__"}
EXCL_BASENAMES = {".env", "settings.json", "server-runtime.json"}
EXCL_SUFFIXES = (".pem", ".key", ".sqlite", ".sqlite-wal", ".sqlite-shm", ".enc", ".pyc")

def is_excluded(rel):
    norm = rel.replace("\\", "/")
    if norm == "caches/opencode.json" or norm.endswith("/caches/opencode.json"):
        return True
    parts = norm.split("/")
    for p in parts:
        if p in EXCL_PARTS or p == ".git":
            return True
    base = parts[-1]
    if base in EXCL_BASENAMES or base.startswith(".env."):
        return True
    if base.endswith(EXCL_SUFFIXES):
        return True
    return False

def strip_creds(url):
    return re.sub(r"(https?://)[^/@]+@", r"\1", url or "")

def git_out(wt, *args):
    p = subprocess.run(["git", "-C", wt, *args], capture_output=True, text=True)
    return p.returncode, p.stdout.strip()

def git_bytes(wt, *args):
    p = subprocess.run(["git", "-C", wt, *args], capture_output=True)
    return p.returncode, p.stdout

def valid_segment(s):
    return bool(s) and s not in (".", "..") and "/" not in s and "\\" not in s and re.fullmatch(r"[A-Za-z0-9._-]+", s) is not None

manifest = []
total_bytes = 0
idx = 0

for repo in sorted(os.listdir(wt_root)):
    if not valid_segment(repo):
        continue
    repo_dir = os.path.join(wt_root, repo)
    if not os.path.isdir(repo_dir) or os.path.islink(repo_dir):
        continue
    for name in sorted(os.listdir(repo_dir)):
        if not valid_segment(name):
            continue
        wt = os.path.join(repo_dir, name)
        if not os.path.isdir(wt) or os.path.islink(wt):
            continue
        rc, inside = git_out(wt, "rev-parse", "--is-inside-work-tree")
        if rc != 0 or inside != "true":
            continue
        rc, head = git_out(wt, "rev-parse", "HEAD")
        if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
            continue
        _, branch = git_out(wt, "rev-parse", "--abbrev-ref", "HEAD")
        if branch == "HEAD":
            branch = ""
        _, common_dir = git_out(wt, "rev-parse", "--git-common-dir")
        if common_dir and not os.path.isabs(common_dir):
            common_dir = os.path.normpath(os.path.join(wt, common_dir))
        main_repo = os.path.dirname(common_dir) if os.path.basename(common_dir) == ".git" else ""
        _, remote = git_out(wt, "remote", "get-url", "origin")
        remote = strip_creds(remote)

        entry_id = f"w{idx}"
        entry_dir = os.path.join(stage, entry_id)
        os.makedirs(entry_dir, mode=0o700, exist_ok=True)
        idx += 1

        # 1. Unpushed commits not reachable from any origin/* ref.
        has_bundle = False
        bundle_path = os.path.join(entry_dir, "unpushed.bundle")
        p_ahead = subprocess.run(
            ["git", "-C", wt, "rev-list", "--count", "HEAD", "--not", "--remotes=origin"],
            capture_output=True, text=True,
        )
        ahead_n = 0
        if p_ahead.returncode == 0 and p_ahead.stdout.strip().isdigit():
            ahead_n = int(p_ahead.stdout.strip())
        if ahead_n > 0:
            pb = subprocess.run(
                ["git", "-C", wt, "bundle", "create", bundle_path, "HEAD", "--not", "--remotes=origin"],
                capture_output=True,
            )
            if pb.returncode == 0 and os.path.isfile(bundle_path) and os.path.getsize(bundle_path) > 0:
                bsize = os.path.getsize(bundle_path)
                if bsize <= max_member and total_bytes + bsize <= max_total:
                    total_bytes += bsize
                    has_bundle = True
                else:
                    print(f"t3-worktrees-enc: warning: bundle too large for {repo}/{name} ({bsize} B); skipping bundle", file=sys.stderr)
                    os.unlink(bundle_path)
            elif os.path.exists(bundle_path):
                os.unlink(bundle_path)

        # 2. Staged + unstaged diffs against tracked files.
        has_staged = False
        rc, staged = git_bytes(wt, "diff", "--binary", "--cached", "HEAD", "--", ".", *EXCL_PATHSPECS)
        if rc != 0:
            print(f"t3-worktrees-enc: warning: staged diff failed for {repo}/{name} (rc={rc})", file=sys.stderr)
        elif staged and len(staged) <= max_member and total_bytes + len(staged) <= max_total:
            with open(os.path.join(entry_dir, "staged.patch"), "wb") as f:
                f.write(staged)
            total_bytes += len(staged)
            has_staged = True

        has_unstaged = False
        rc, unstaged = git_bytes(wt, "diff", "--binary", "--", ".", *EXCL_PATHSPECS)
        if rc != 0:
            print(f"t3-worktrees-enc: warning: unstaged diff failed for {repo}/{name} (rc={rc})", file=sys.stderr)
        elif unstaged and len(unstaged) <= max_member and total_bytes + len(unstaged) <= max_total:
            with open(os.path.join(entry_dir, "unstaged.patch"), "wb") as f:
                f.write(unstaged)
            total_bytes += len(unstaged)
            has_unstaged = True

        # 3. Untracked unignored files (excluding secrets/build outputs/symlinks).
        has_untracked = False
        rc, raw_list = git_bytes(wt, "ls-files", "--others", "--exclude-standard", "-z")
        if rc == 0 and raw_list:
            wt_real = os.path.realpath(wt)
            ut_path = os.path.join(entry_dir, "untracked.tar")
            ut_added = 0
            ut_bytes = 0
            with tarfile.open(ut_path, "w") as tf:
                for raw_rel in raw_list.split(b"\x00"):
                    if not raw_rel:
                        continue
                    try:
                        rel = raw_rel.decode("utf-8")
                    except UnicodeDecodeError:
                        continue
                    if rel.startswith("/") or ".." in rel.split("/") or is_excluded(rel):
                        continue
                    full = os.path.join(wt, rel)
                    if os.path.islink(full) or not os.path.isfile(full):
                        continue
                    if not os.path.realpath(full).startswith(wt_real + os.sep):
                        continue
                    try:
                        st = os.stat(full)
                    except OSError:
                        continue
                    if st.st_size > max_member or total_bytes + ut_bytes + st.st_size > max_total:
                        print(f"t3-worktrees-enc: warning: skipping oversized untracked file {repo}/{name}/{rel} ({st.st_size} B)", file=sys.stderr)
                        continue
                    with open(full, "rb") as src_f:
                        data = src_f.read()
                    ti = tarfile.TarInfo(rel)
                    ti.size = len(data)
                    ti.mode = st.st_mode & 0o777
                    tf.addfile(ti, io.BytesIO(data))
                    ut_added += 1
                    ut_bytes += len(data)
            if ut_added > 0 and os.path.getsize(ut_path) > 0:
                total_bytes += ut_bytes
                has_untracked = True
            elif os.path.exists(ut_path):
                os.unlink(ut_path)

        manifest.append({
            "id": entry_id,
            "repo": repo,
            "name": name,
            "main_repo": main_repo,
            "remote": remote,
            "branch": branch,
            "head": head,
            "ahead_count": ahead_n,
            "has_bundle": has_bundle,
            "has_staged": has_staged,
            "has_unstaged": has_unstaged,
            "has_untracked": has_untracked,
        })
        print(f"t3-worktrees-enc: staged {repo}/{name} (branch={branch or 'DETACHED'}, ahead={ahead_n}, bundle={has_bundle}, staged={has_staged}, unstaged={has_unstaged}, untracked={has_untracked})", file=sys.stderr)

if not manifest:
    print("0")
    sys.exit(0)

with open(os.path.join(stage, "manifest.json"), "w", encoding="utf-8") as f:
    json.dump({"version": 1, "worktrees": manifest}, f, indent=2)

print(len(manifest))
EOF
)" || { rm -rf "$stage" "$tar_tmp"; skip "staging failed"; return 0; }

  if [ "${count:-0}" = "0" ]; then
    rm -rf "$stage" "$tar_tmp"
    log "no live worktrees found; skipping backup (prior backup preserved)."
    return 0
  fi

  if ! tar -C "$stage" -cf "$tar_tmp" . 2>/dev/null || [ ! -s "$tar_tmp" ]; then
    rm -rf "$stage" "$tar_tmp"
    skip "tar creation failed"
    return 0
  fi
  rm -rf "$stage"

  if command -v zstd >/dev/null 2>&1; then
    ext="zst"
    comp="$(mktemp /tmp/t3-wt-comp-XXXXXX.zst)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! zstd -3 -T0 -q -f -o "$comp" "$tar_tmp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$tar_tmp" "$comp"
      skip "zstd compression failed"
      return 0
    fi
  elif command -v gzip >/dev/null 2>&1; then
    ext="gz"
    comp="$(mktemp /tmp/t3-wt-comp-XXXXXX.gz)" || { rm -f "$tar_tmp"; skip "mktemp failed"; return 0; }
    rm -f "$comp"
    if ! gzip -3 -c "$tar_tmp" > "$comp" 2>/dev/null || [ ! -s "$comp" ]; then
      rm -f "$tar_tmp" "$comp"
      skip "gzip compression failed"
      return 0
    fi
  else
    ext=""
    comp="$tar_tmp"
  fi
  if [ "$comp" != "$tar_tmp" ]; then
    rm -f "$tar_tmp"
  fi

  enc_tmp="$(mktemp /tmp/t3-wt-enc-XXXXXX.enc)" || { rm -f "$comp"; skip "mktemp failed"; return 0; }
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
  rm -f "$CACHE_DIR/$BASE_NAME.zst.enc" "$CACHE_DIR/$BASE_NAME.gz.enc" "$CACHE_DIR/$BASE_NAME.enc"
  if [ -n "$ext" ]; then
    out_path="$CACHE_DIR/$BASE_NAME.$ext.enc"
  else
    out_path="$CACHE_DIR/$BASE_NAME.enc"
  fi
  if ! mv -f "$enc_tmp" "$out_path" 2>/dev/null || [ ! -s "$out_path" ]; then
    rm -f "$enc_tmp"
    skip "could not move encrypted archive to $out_path"
    return 0
  fi
  chmod 600 "$out_path" 2>/dev/null || true
  log "backed up $count worktree(s) -> $out_path ($(wc -c < "$out_path" | tr -d ' ') bytes encrypted ${ext:-raw})"

  if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "have=1" >> "$GITHUB_OUTPUT"
    echo "artifact_path=$out_path" >> "$GITHUB_OUTPUT"
  fi
  return 0
}

try_restore() {
  local enc="$1" dec tar_tmp stage
  [ -s "$enc" ] || return 1
  dec="$(mktemp /tmp/t3-wt-dec-XXXXXX)" || { skip "mktemp failed"; return 1; }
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
      tar_tmp="$(mktemp /tmp/t3-wt-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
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
      tar_tmp="$(mktemp /tmp/t3-wt-raw-XXXXXX.tar)" || { rm -f "$dec"; return 1; }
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

  stage="$(mktemp -d /tmp/t3-wt-restore-XXXXXX)" || { rm -f "$tar_tmp"; return 1; }
  if ! python3 - "$tar_tmp" "$stage" "$WT_ROOT" "$WORK_ROOT" "$GITHUB_WORKSPACE" "$MAX_MEMBER_BYTES" "$MAX_TOTAL_BYTES" <<'EOF'
import json, os, re, shutil, stat, subprocess, sys, tarfile

archive, stage, wt_root, work_root, main_ws, max_member, max_total = (
    sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5], int(sys.argv[6]), int(sys.argv[7])
)

ENTRY_RE = re.compile(r"^w[0-9]+/(unpushed\.bundle|staged\.patch|unstaged\.patch|untracked\.tar)$")

def allowed_outer(name):
    n = name.lstrip("./") if name.startswith("./") else name
    if n == "" or n == ".":
        return False
    if n.startswith("/") or "\\" in n:
        return False
    parts = n.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return n == "manifest.json" or bool(ENTRY_RE.match(n))

def safe_extract_outer():
    total = 0
    with tarfile.open(archive, "r:") as tf:
        for m in tf.getmembers():
            raw = m.name
            if m.isdir() and raw in (".", "./"):
                continue
            if m.islnk() or m.issym():
                raise ValueError(f"unsafe link entry: {raw}")
            if m.isdir():
                norm = raw[2:] if raw.startswith("./") else raw
                norm = norm.rstrip("/")
                if re.fullmatch(r"w[0-9]+", norm):
                    os.makedirs(os.path.join(stage, norm), mode=0o700, exist_ok=True)
                    continue
                raise ValueError(f"unexpected directory entry: {raw}")
            if not m.isfile():
                raise ValueError(f"non-file entry: {raw}")
            norm = raw[2:] if raw.startswith("./") else raw
            if not allowed_outer(norm):
                raise ValueError(f"unexpected archive entry: {raw}")
            if m.size < 0 or m.size > max_member:
                raise ValueError(f"oversized entry: {norm} ({m.size} B)")
            total += m.size
            if total > max_total:
                raise ValueError("archive exceeds total size limit")
            src = tf.extractfile(m)
            if src is None:
                raise ValueError(f"unreadable entry: {norm}")
            dest = os.path.join(stage, norm)
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            with src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.chmod(dest, 0o600)

def valid_segment(s):
    return bool(s) and s not in (".", "..") and "/" not in s and "\\" not in s and re.fullmatch(r"[A-Za-z0-9._-]+", s) is not None

def strip_creds(url):
    return re.sub(r"(https?://)[^/@]+@", r"\1", url or "")

def find_main_repo(item):
    cand = item.get("main_repo") or ""
    if cand and os.path.isdir(cand) and os.path.exists(os.path.join(cand, ".git")):
        return cand
    # Try matching repo name against main workspace or sibling repos under work_root.
    want_remote = strip_creds(item.get("remote") or "").rstrip("/").removesuffix(".git")
    search_dirs = [main_ws]
    if os.path.isdir(work_root):
        for d in sorted(os.listdir(work_root)):
            p = os.path.join(work_root, d)
            if os.path.isdir(p):
                search_dirs.append(p)
    for d in search_dirs:
        if not os.path.exists(os.path.join(d, ".git")):
            continue
        if want_remote:
            p = subprocess.run(["git", "-C", d, "remote", "get-url", "origin"], capture_output=True, text=True)
            if p.returncode == 0:
                got = strip_creds(p.stdout.strip()).rstrip("/").removesuffix(".git")
                if got == want_remote:
                    return d
    return ""

def safe_extract_untracked(ut_tar, wt_dir):
    wt_real = os.path.realpath(wt_dir)
    restored = 0
    with tarfile.open(ut_tar, "r:") as tf:
        for m in tf.getmembers():
            if m.islnk() or m.issym() or not m.isfile():
                continue
            rel = m.name[2:] if m.name.startswith("./") else m.name
            if not rel or rel.startswith("/") or "\\" in rel:
                continue
            parts = rel.split("/")
            if any(p in ("", ".", "..", ".git") for p in parts):
                continue
            dest = os.path.join(wt_dir, rel)
            dest_dir = os.path.dirname(dest)
            os.makedirs(dest_dir, exist_ok=True)
            dest_dir_real = os.path.realpath(dest_dir)
            if dest_dir_real != wt_real and not dest_dir_real.startswith(wt_real + os.sep):
                continue
            if os.path.islink(dest):
                continue
            src = tf.extractfile(m)
            if src is None:
                continue
            with src, open(dest, "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.chmod(dest, (m.mode & 0o777) or 0o644)
            restored += 1
    return restored

safe_extract_outer()
man_path = os.path.join(stage, "manifest.json")
if not os.path.isfile(man_path):
    raise ValueError("missing manifest.json")
with open(man_path, "r", encoding="utf-8") as f:
    doc = json.load(f)
items = doc.get("worktrees") if isinstance(doc, dict) else None
if not isinstance(items, list):
    raise ValueError("invalid manifest.json")

os.makedirs(wt_root, exist_ok=True)
ok_count = 0
for item in items:
    eid = item.get("id", "")
    repo = item.get("repo", "")
    name = item.get("name", "")
    branch = item.get("branch", "") or ""
    head = item.get("head", "") or ""
    if not re.fullmatch(r"w[0-9]+", eid) or not valid_segment(repo) or not valid_segment(name):
        print(f"t3-worktrees-enc: skipping invalid manifest entry {repo}/{name}")
        continue
    if not re.fullmatch(r"[0-9a-f]{40}", head):
        print(f"t3-worktrees-enc: skipping {repo}/{name} (invalid head SHA)")
        continue

    target = os.path.join(wt_root, repo, name)
    if os.path.exists(target):
        print(f"t3-worktrees-enc: {repo}/{name} already exists; skipping.")
        ok_count += 1
        continue

    main_repo = find_main_repo(item)
    if not main_repo:
        print(f"t3-worktrees-enc: warning: main repo missing for {repo}/{name}; skipping.")
        continue

    entry_dir = os.path.join(stage, eid)
    bundle = os.path.join(entry_dir, "unpushed.bundle")
    if item.get("has_bundle") and os.path.isfile(bundle):
        fetch_ref = f"HEAD:refs/heads/{branch}" if branch else "HEAD"
        pf = subprocess.run(["git", "-C", main_repo, "fetch", "--force", bundle, fetch_ref], capture_output=True, text=True)
        if pf.returncode != 0:
            # Try fetching bare HEAD if branch already checked out or ref refused.
            pf = subprocess.run(["git", "-C", main_repo, "fetch", bundle, "HEAD"], capture_output=True, text=True)
            if pf.returncode != 0:
                print(f"t3-worktrees-enc: warning: bundle fetch failed for {repo}/{name}: {pf.stderr.strip()}")

    # Ensure commit exists in main_repo before creating worktree.
    pc = subprocess.run(["git", "-C", main_repo, "cat-file", "-e", f"{head}^{{commit}}"], capture_output=True)
    if pc.returncode != 0:
        print(f"t3-worktrees-enc: warning: commit {head[:10]} missing for {repo}/{name}; skipping.")
        continue

    if branch:
        pchk = subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True)
        if pchk.returncode != 0:
            print(f"t3-worktrees-enc: warning: invalid branch name {branch!r} for {repo}/{name}; restoring detached.")
            branch = ""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    if branch:
        pw = subprocess.run(["git", "-C", main_repo, "worktree", "add", "--force", "-B", branch, target, head], capture_output=True, text=True)
    else:
        pw = subprocess.run(["git", "-C", main_repo, "worktree", "add", "--force", "--detach", target, head], capture_output=True, text=True)
    if pw.returncode != 0:
        print(f"t3-worktrees-enc: warning: git worktree add failed for {repo}/{name}: {pw.stderr.strip()}")
        continue

    staged = os.path.join(entry_dir, "staged.patch")
    if item.get("has_staged") and os.path.isfile(staged):
        pa = subprocess.run(["git", "-C", target, "apply", "--index", staged], capture_output=True, text=True)
        if pa.returncode != 0:
            print(f"t3-worktrees-enc: warning: staged.patch failed for {repo}/{name}: {pa.stderr.strip()}")

    unstaged = os.path.join(entry_dir, "unstaged.patch")
    if item.get("has_unstaged") and os.path.isfile(unstaged):
        pa = subprocess.run(["git", "-C", target, "apply", unstaged], capture_output=True, text=True)
        if pa.returncode != 0:
            print(f"t3-worktrees-enc: warning: unstaged.patch failed for {repo}/{name}: {pa.stderr.strip()}")

    ut_tar = os.path.join(entry_dir, "untracked.tar")
    ut_n = 0
    if item.get("has_untracked") and os.path.isfile(ut_tar):
        ut_n = safe_extract_untracked(ut_tar, target)

    print(f"t3-worktrees-enc: restored {repo}/{name} (branch={branch or 'DETACHED'}, head={head[:10]}, untracked={ut_n})")
    ok_count += 1

print(f"t3-worktrees-enc: restore complete ({ok_count}/{len(items)} worktree(s) ready).")
EOF
  then
    rm -rf "$stage" "$tar_tmp"
    skip "archive validation/restore failed for $(basename "$enc")"
    return 1
  fi
  rm -rf "$stage" "$tar_tmp"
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
    log "no GH_TOKEN; skipping artifact fallback"
    return 0
  fi

  local ids me id dl_dir
  me="${GITHUB_RUN_ID:-}"
  ids="$(gh run list --workflow remote-t3.yml --limit 10 --json databaseId --jq '.[].databaseId' 2>/dev/null || true)"
  for id in $ids; do
    [ "$id" = "$me" ] && continue
    dl_dir="$(mktemp -d /tmp/t3-wt-dl-XXXXXX)" || { skip "mktemp failed"; return 0; }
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
  log "no usable $ARTIFACT_NAME backup found."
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
