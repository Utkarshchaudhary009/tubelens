---
name: create-shared-skill
description: Use whenever creating, importing, or updating a skill so it is placed in the shared ~/.agents/skills root, follows validation/safety rules, and is linked and persisted across OpenCode, Codex, and Antigravity.
---

# Create Shared Skill Workflow

Whenever asked to create or install a new skill, follow this workflow instead of writing directly into a single provider's directory.

## 1. Choose scope
- **Global (default, all repos & providers):** `~/.agents/skills/<skill-name>/SKILL.md`
- **Project-only (versioned with this repo):** `<repo>/.agents/skills/<skill-name>/SKILL.md`

Never create user skills inside `~/.codex/skills/.system/`, `~/.config/opencode/skills/` (symlinked), or `~/.gemini/config/skills/` (symlinked) directly if they belong globally — always write to `~/.agents/skills/<skill-name>/`.

## 2. Validate name & check collisions
- Use lowercase kebab-case (`^[a-z0-9][a-z0-9-]*$`, short and descriptive).
- Check for existing skills first:
  ```bash
  ls ~/.agents/skills/
  ```
- If a skill with the same purpose already exists, update it instead of creating a duplicate.

## 3. Author `SKILL.md`
Create `~/.agents/skills/<skill-name>/SKILL.md` (or `<repo>/.agents/skills/<skill-name>/SKILL.md` for project scope) with required YAML frontmatter:

```markdown
---
name: <skill-name>
description: Clear one-sentence trigger describing when any agent should use this skill.
---

# <Title>

Concise, actionable instructions, commands, and edge cases.
```

Rules:
- Keep instructions focused and practical; put helper scripts/references inside the same skill folder.
- **No secrets or junk:** never place API keys, tokens, `auth.json`, `node_modules/`, `.git/`, `*.enc`, or symlinks pointing outside the skill folder inside any skill directory (they are excluded or rejected by `scripts/t3-global-opencode.sh` backup/restore).
- Keep individual files well under 10 MB (total global skills archive limit is 50 MB).

## 4. Link into all providers (global skills)
OpenCode (`~/.config/opencode/skills`) and Antigravity (`~/.gemini/config/skills`, `~/.gemini/antigravity-cli/skills`, and per-profile `<profile>/config/skills`) are directory symlinks to `~/.agents/skills`, so they see new skills immediately.

Codex keeps its built-in `.system/` directory inside `~/.codex/skills/`, so each shared skill needs a per-skill symlink. Run:

```bash
bash scripts/t3-shared-skills.sh link
```

(If outside the `tubelens` repo: `ln -sfn "$HOME/.agents/skills/<skill-name>" "$HOME/.codex/skills/<skill-name>"`.)

## 5. Verify
Confirm the skill is valid and visible from every provider:

```bash
ls -la ~/.agents/skills/<skill-name>/SKILL.md \
       ~/.config/opencode/skills/<skill-name>/SKILL.md \
       ~/.codex/skills/<skill-name>/SKILL.md \
       ~/.gemini/config/skills/<skill-name>/SKILL.md
```

In `remote-t3`, `scripts/t3-global-opencode.sh` automatically encrypts and persists `~/.agents/skills/` (via `find -H` through `~/.config/opencode/skills`) across runner restarts, and `scripts/t3-shared-skills.sh link` re-establishes all symlinks on every boot.
