---
name: harness-init
description: "Connect the current git repository to the harness: create the .harness/verify check script, the task file, and .gitignore entries. Safe to re-run."
disable-model-invocation: true
---

Set up the harness for this repository. Facts first; do not invent commands.

1. Require a git repository (`git rev-parse --git-dir`). If missing, stop and say the gate needs git.
2. Find how this project verifies itself: read CLAUDE.md/AGENTS.md, README, package.json / Makefile / pyproject.toml / CI workflow. Pick the SHORTEST command set that proves the code works (tests, plus typecheck or lint if the project has them).
3. Write `.harness/verify` as a bash script (`#!/usr/bin/env bash`, `set -euo pipefail`, run from the repo root, exit 0 only if everything passes) and `chmod +x` it. Run it once and report the exact result. If it fails on a clean tree, tell the operator instead of hiding the failure.
4. Create `.harness/task.md` from `${CLAUDE_SKILL_DIR}/../../templates/task.md` only if it does not exist.
5. Append to `.gitignore` if missing: `.harness/state/` and `.harness/out/`.
6. Do not touch `.claude/settings.json`. If the repo has no CLAUDE.md, suggest the built-in `/init`; do not write a competing one.
7. Ensure defaults: merge `"effortLevel": "medium"`, `"outputStyle": "Concise"` and `"language": "Russian"` into `.claude/settings.local.json` (create it if missing; keep every existing key, only add a key when absent — never overwrite a value the operator already set). Do not add them to `.claude/settings.json`.
8. Only if this run created `.harness/verify` (never on a re-run): protect it from the model. Merge `"Edit(**/.harness/verify)"` into `permissions.deny` of `.claude/settings.local.json` (create the file and the array if missing; keep every existing rule). Use exactly this form: `Edit` rules also cover Write/NotebookEdit, `Write(...)` rules match nothing, a leading `/` anchors at the settings file's directory (wrong for `--settings`, `~/.claude/` in user settings), and a plain `Edit(.harness/verify)` anchors at the session's working directory only (measured: it does not protect `sub/.harness/verify`; `**/` does, and still protects the root one). Deny rules hold in `bypassPermissions` mode too; a Bash write can still bypass it, only a sandbox closes that.
9. Report what was created. If the deny rule was added, say so explicitly: "added Edit(**/.harness/verify) to permissions.deny; to change verify, remove the rule or ask the operator". Re-running only reports differences and never overwrites an existing `.harness/verify`.
