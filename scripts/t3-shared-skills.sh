#!/usr/bin/env bash
# t3-shared-skills.sh — maintain ~/.agents/skills as the single canonical
# global skills directory and link it into OpenCode, Codex, and Antigravity.
#
# Layout:
#   Canonical root:  ~/.agents/skills/
#   OpenCode:        ~/.config/opencode/skills         -> ~/.agents/skills
#   Codex:           ~/.codex/skills/<name>            -> ~/.agents/skills/<name>
#                    (preserves ~/.codex/skills/.system/ and dot-entries)
#   Antigravity:     ~/.gemini/config/skills           -> ~/.agents/skills
#                    ~/.gemini/antigravity-cli/skills  -> ~/.agents/skills
#                    ~/.t3/userdata/providers/antigravity/*/config/skills
#                                                      -> ~/.agents/skills
#   Qoder:           ~/.qoder/skills                   -> ~/.agents/skills
#                    (Qoder also scans ~/.agents/skills natively)
#
# Persistence:
#   remote-t3 runs `t3-shared-skills.sh link` after restoring backups (before
#   `t3 serve`) AND before `t3-global-opencode.sh backup` (which uses
#   `find -H` to back up all regular files under ~/.agents/skills via
#   ~/.config/opencode/skills into global-opencode.tar.enc).
#   If ~/.agents/skills/create-shared-skill/SKILL.md does not exist yet, it
#   is seeded from this repo's .agents/skills/create-shared-skill/SKILL.md.
#
# Environment:
#   HOME              root directory (overridable for tests).
#   GITHUB_WORKSPACE  optional repo root used to locate the seed workflow skill.
#
# Fail-open: never fails a job, never deletes Codex .system/ skills, and
# never overwrites a newer file in ~/.agents/skills with an older copy.
set -u

MODE="${1:-link}"
case "$MODE" in
  link|sync) ;;
  *)
    echo "usage: $0 [link]" >&2
    exit 2
    ;;
esac

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." 2>/dev/null && pwd || pwd)"
if [ ! -f "$REPO_ROOT/.agents/skills/create-shared-skill/SKILL.md" ] && [ -n "${GITHUB_WORKSPACE:-}" ]; then
  REPO_ROOT="$GITHUB_WORKSPACE"
fi

python3 - "$HOME" "$REPO_ROOT" <<'EOF'
import os, shutil, sys

home = os.path.abspath(sys.argv[1])
repo_root = os.path.abspath(sys.argv[2])
canonical = os.path.join(home, ".agents", "skills")
excluded_names = {"auth.json", "node_modules", ".git"}

os.makedirs(canonical, mode=0o700, exist_ok=True)
try:
    os.chmod(canonical, 0o700)
except OSError:
    pass

def is_same_link(path, target):
    if not os.path.islink(path):
        return False
    cur = os.readlink(path)
    return os.path.realpath(cur if os.path.isabs(cur) else os.path.join(os.path.dirname(path), cur)) == os.path.realpath(target)

def merge_dir_into(src_dir, dst_dir):
    """Merge regular files from src_dir into dst_dir without losing newer files."""
    if os.path.islink(src_dir) or not os.path.isdir(src_dir):
        return 0
    copied = 0
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        dirs[:] = [d for d in dirs if d not in excluded_names and not os.path.islink(os.path.join(root, d))]
        rel_root = os.path.relpath(root, src_dir)
        target_root = dst_dir if rel_root == "." else os.path.join(dst_dir, rel_root)
        os.makedirs(target_root, mode=0o700, exist_ok=True)
        for name in files:
            if name in excluded_names or name.endswith(".enc") or name.endswith("~"):
                continue
            src = os.path.join(root, name)
            if os.path.islink(src) or not os.path.isfile(src):
                continue
            dst = os.path.join(target_root, name)
            if os.path.lexists(dst):
                if os.path.islink(dst):
                    continue
                try:
                    if os.stat(src).st_mtime <= os.stat(dst).st_mtime:
                        continue
                except OSError:
                    continue
            tmp = dst + f".tmp.{os.getpid()}"
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)
            copied += 1
    return copied

def ensure_dir_symlink(link_path, target, label):
    os.makedirs(os.path.dirname(link_path), mode=0o700, exist_ok=True)
    if is_same_link(link_path, target):
        return
    if os.path.islink(link_path):
        os.unlink(link_path)
    elif os.path.isdir(link_path):
        copied = merge_dir_into(link_path, target)
        if copied:
            print(f"t3-shared-skills: migrated {copied} file(s) from {link_path} -> {target}")
        shutil.rmtree(link_path)
    elif os.path.exists(link_path):
        print(f"t3-shared-skills: warning: {link_path} is not a directory/symlink; leaving untouched ({label})")
        return
    os.symlink(target, link_path)
    print(f"t3-shared-skills: linked {link_path} -> {target} ({label})")

# 1. OpenCode (~/.config/opencode/skills -> ~/.agents/skills)
opencode_skills = os.path.join(home, ".config", "opencode", "skills")
ensure_dir_symlink(opencode_skills, canonical, "opencode")

# 2. Antigravity global roots
ensure_dir_symlink(os.path.join(home, ".gemini", "config", "skills"), canonical, "antigravity")
ensure_dir_symlink(os.path.join(home, ".gemini", "antigravity-cli", "skills"), canonical, "antigravity-cli")

# 3. Antigravity per-instance profile roots
agy_root = os.path.join(home, ".t3", "userdata", "providers", "antigravity")
if os.path.isdir(agy_root) and not os.path.islink(agy_root):
    for name in sorted(os.listdir(agy_root)):
        prof = os.path.join(agy_root, name)
        if os.path.islink(prof) or not os.path.isdir(prof):
            continue
        ensure_dir_symlink(os.path.join(prof, "config", "skills"), canonical, f"antigravity:{name[:8]}")

# 4. Qoder (~/.qoder/skills -> ~/.agents/skills; Qoder also scans ~/.agents/skills natively)
ensure_dir_symlink(os.path.join(home, ".qoder", "skills"), canonical, "qoder")

# 5. Codex (~/.codex/skills/<skill> -> ~/.agents/skills/<skill>, preserving .system/)
codex_skills = os.path.join(home, ".codex", "skills")
os.makedirs(codex_skills, mode=0o700, exist_ok=True)
canonical_real = os.path.realpath(canonical)

# Migrate any non-hidden real skill dir created directly in ~/.codex/skills/
for name in sorted(os.listdir(codex_skills)):
    if name.startswith("."):
        continue
    entry = os.path.join(codex_skills, name)
    if os.path.islink(entry):
        raw_target = os.readlink(entry)
        resolved = raw_target if os.path.isabs(raw_target) else os.path.join(codex_skills, raw_target)
        # Clean up dangling symlinks that we previously created into ~/.agents/skills
        if resolved.startswith(canonical_real + os.sep) and not os.path.exists(entry):
            os.unlink(entry)
        continue
    if os.path.isdir(entry):
        dst = os.path.join(canonical, name)
        os.makedirs(dst, mode=0o700, exist_ok=True)
        copied = merge_dir_into(entry, dst)
        if copied:
            print(f"t3-shared-skills: migrated {copied} file(s) from {entry} -> {dst}")
        shutil.rmtree(entry)

# Seed create-shared-skill workflow skill from repo if absent
seed_src = os.path.join(repo_root, ".agents", "skills", "create-shared-skill", "SKILL.md")
seed_dst_dir = os.path.join(canonical, "create-shared-skill")
seed_dst = os.path.join(seed_dst_dir, "SKILL.md")
if os.path.isfile(seed_src) and not os.path.exists(seed_dst):
    os.makedirs(seed_dst_dir, mode=0o700, exist_ok=True)
    shutil.copy2(seed_src, seed_dst)
    os.chmod(seed_dst, 0o600)
    print(f"t3-shared-skills: seeded {seed_dst}")

# Ensure every non-hidden skill directory in ~/.agents/skills is linked into ~/.codex/skills
linked = 0
for name in sorted(os.listdir(canonical)):
    if name.startswith("."):
        continue
    src = os.path.join(canonical, name)
    if os.path.islink(src) or not os.path.isdir(src):
        continue
    dst = os.path.join(codex_skills, name)
    if is_same_link(dst, src):
        linked += 1
        continue
    if os.path.islink(dst):
        raw_target = os.readlink(dst)
        resolved = raw_target if os.path.isabs(raw_target) else os.path.join(codex_skills, raw_target)
        if resolved.startswith(canonical_real + os.sep):
            os.unlink(dst)
        else:
            print(f"t3-shared-skills: warning: leaving non-managed symlink {dst}")
            continue
    elif os.path.exists(dst):
        print(f"t3-shared-skills: warning: leaving existing path {dst}")
        continue
    os.symlink(src, dst)
    linked += 1

print(f"t3-shared-skills: {linked} shared skill(s) linked into {codex_skills} (canonical: {canonical})")
EOF
exit 0
