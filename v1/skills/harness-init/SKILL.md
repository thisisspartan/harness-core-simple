---
name: harness-init
description: "Connect the current git repository to the harness: create the .harness/verify check script, the task file, and .gitignore entries. Safe to re-run."
disable-model-invocation: true
---

Set up the harness for this repository. Facts first; do not invent commands.

1. Require a git repository (`git rev-parse --git-dir`). If missing, stop and say the gate needs git.
2. Find how this project verifies itself: read CLAUDE.md/AGENTS.md, README, package.json / Makefile / pyproject.toml / CI workflow. Pick the SHORTEST command set that proves the code works (tests, plus typecheck or lint if the project has them).
3. Deny pre-check before writing: read `.claude/settings.local.json`. If `permissions.deny` already contains a rule matching `.harness/verify` (e.g. `Edit(**/.harness/verify)` left from an earlier run) while `.harness/verify` does not exist — the operator deleted `.harness/` but the rule survived, and step 4's write will be denied. Say so explicitly, name the rule, and ask the operator to remove it; do not retry the same blocked call and do not bypass it with Bash.
4. Empty-project rule: if the repo has no discoverable check (no tests, build, lint, typecheck — e.g. only an empty directory or a bare README), do NOT fabricate a `exit 0` verify: a fake script makes the gate report PASS for a project nothing checks. Report "gate stays OFF: no real check found" and ask the operator for the command. Otherwise write `.harness/verify` as a bash script (`#!/usr/bin/env bash`, `set -euo pipefail`, run from the repo root, exit 0 only if everything passes) and `chmod +x` it. Run it once and report the exact result. If it fails on a clean tree, tell the operator instead of hiding the failure.
5. Create `.harness/task.md` from `${CLAUDE_SKILL_DIR}/../../templates/task.md` only if it does not exist.
6. Append to `.gitignore` if missing: `.harness/state/` and `.harness/out/`.
7. Do not touch `.claude/settings.json`. If the repo has no CLAUDE.md, suggest the built-in `/init`; do not write a competing one.
8. Ensure defaults: merge `"effortLevel": "medium"`, `"outputStyle": "Concise"` and `"language": "Russian"` into `.claude/settings.local.json` (create it if missing; keep every existing key, only add a key when absent — never overwrite a value the operator already set). Do not add them to `.claude/settings.json`.
9. Only if this run created `.harness/verify` (never on a re-run): protect it from the model. Merge `"Edit(**/.harness/verify)"` into `permissions.deny` of `.claude/settings.local.json` (create the file and the array if missing; keep every existing rule). Use exactly this form: `Edit` rules also cover Write/NotebookEdit, `Write(...)` rules match nothing, a leading `/` anchors at the settings file's directory (wrong for `--settings`, `~/.claude/` in user settings), and a plain `Edit(.harness/verify)` anchors at the session's working directory only (measured: it does not protect `sub/.harness/verify`; `**/` does, and still protects the root one). Deny rules hold in `bypassPermissions` mode too; a Bash write can still bypass it, only a sandbox closes that.
10. Report what was created. If the deny rule was added, say so explicitly: "added Edit(**/.harness/verify) to permissions.deny; to change verify, remove the rule or ask the operator". Re-running only reports differences and never overwrites an existing `.harness/verify`.
