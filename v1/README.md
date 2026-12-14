# harness-core 1.0

Minimal harness for Claude Code. Five hooks, one subagent, two skills. Everything else is native Claude Code.

Evolution rule: every hook must have a measured reason to exist, minimal overhead, and a test proving it has no false positives.

- **SessionStart** (startup, resume, clear, compact, fork): prints the kernel, `.harness/task.md` and live state as context.
- **Stop**: runs `.harness/verify` (a script you own; exit 0 = pass). While it fails, the stop is blocked, at most 3 times in a row.
- **PreToolUse** (`loop_guard.py`): blocks a runaway agent — 8 identical tool calls or 3 alternating A-B cycles in a row (per session and agent).
- **PostToolBatch** (`bad_call.py`): counts consecutive batches with rejected tool calls; hint at 2, stops the loop at 6 (state isolated per session and agent).
- **PreCompact** (`precompact.py`): prints a plain-text briefing (task.md + changed files) for the summarizer; writes nothing to disk.
- **digest** subagent: runs noisy commands in an isolated context.
- **/harness-core:harness-init**: creates `.harness/verify`, the task file and `.gitignore` entries.
- **/harness-core:stopdiag**: when the operator says the agent stopped or stalled, classifies the stop from `.harness/state` logs (`CLASS` codes; knowledge base in `docs/STOP-DIAGNOSIS.md`).

Install: `claude plugin install` from your marketplace, or `claude --plugin-dir /path/to/harness-core`.
Requires git and python3. Minimum verified Claude Code version: **2.1.311** — `hooks.json` uses `PostToolBatch`/`PreCompact`, and on 2.1.88 the whole hooks file fails validation with `Registered 0 hooks` (silent: the plugin loads but guards are dead). Run unit tests, `claude plugin validate` and live E2E (`tests/e2e/run.sh`) only on 2.1.311. Kill switch: `HARNESS_GATE=0`. Tests: `python3 -m unittest discover -s tests`.
Local model server: see `examples/local-server.settings.example.json` and pass it with `--settings`.
