# harness-core 1.0

Minimal harness for Claude Code. Four hooks, one subagent, two skills. Everything else is native Claude Code.

Evolution rule: every hook must have a measured reason to exist, minimal overhead, and a test proving it has no false positives.

- **SessionStart** (startup, resume, clear, compact, fork): prints the kernel, `.harness/task.md` and live state as context.
- **Stop**: runs `.harness/verify` (a script you own; exit 0 = pass). While it fails, the stop is blocked, at most 3 times in a row.
- **PreToolUse** (`loop_guard.py`): blocks a runaway agent — 8 identical tool calls (`HARNESS_LOOP_SAME_N`, 3 in the Strata example) or 3 cycles of length 2..4 in a row, per session and agent. Blocks 1 and 2 only deny the call; the 3rd consecutive block (`STOP_BLOCKS=3`) stops the loop with `continue: false` + `permissionDecision: deny` and clears the guard state. A no-op `Edit` (`old_string == new_string`) counts in the same per-agent counter of consecutive blocks, whatever the kind of loop; only an allowed call resets it.
- **PreCompact** (`precompact.py`): prints a plain-text briefing (task.md + changed files + up to 15 recently inspected paths, newest first, read from the last 256 KB of the transcript) for the summarizer; writes nothing to disk. The path list exists because the re-orientation tax is measured, not guessed: 48.5% of all calls after the first compaction in self-aware and 42.3% in infer-mon land in the 15 minutes right after one (`metrics.py`). Missing/broken transcript → the block is skipped, the brief still prints.
- **digest** subagent: runs noisy commands in an isolated context.
- **digest rule rewrite on one local GPU**: if `CLAUDE_CODE_SUBAGENT_MODEL == ANTHROPIC_MODEL` (both examples set them equal — a subagent would pay for a second full prompt on the same GPU) or `HARNESS_LOCAL_SINGLE_GPU=1`, `start.py` rewrites that one kernel clause to: redirect noisy output to `.harness/out/<name>.log` and print `tail -n 60` of it, `digest` only for >400 lines. The rest of the kernel is untouched; `--- state ---` prints which rule is in force (`digest rule: subagent` / `local disk`), plus `plugin_root=` and `loop_same_n=` (the same `HARNESS_LOOP_SAME_N` the guard reads, default 8).
- **/harness-core:harness-init**: creates `.harness/verify`, the task file and `.gitignore` entries.
- `loop_guard` interventions append one JSONL line to `.harness/state/guard.jsonl` (`ts/session/agent/tool/guard/action/reason`) — only in projects that already have `.harness/`; allowed calls are not logged.
- `/harness-core:harness-init` adds `"Edit(**/.harness/verify)"` to `permissions.deny` of the project's `.claude/settings.local.json` in the run that creates `.harness/verify` (never on a re-run), so the model cannot rewrite its own checker with Edit/Write. Remove the rule to let the model change verify. The `**/` form also covers a nested `sub/.harness/verify`, which the plain relative form does not. A Bash write is not covered (only a sandbox closes that).
- **/harness-core:stopdiag**: when the operator says the agent stopped or stalled, classifies the stop from `.harness/state` logs (`CLASS` codes; knowledge base in `docs/STOP-DIAGNOSIS.md`).
- **`scripts/metrics.py`** (not a hook, run it by hand): read-only report over one session transcript plus `.harness/state/*.jsonl` — `python3 v1/scripts/metrics.py --project <dir> [--transcript <jsonl>] [--json]`. It prints `observer: verify=… guard=…` first, because `OFF` means *no measurement happened here*, not *nothing went wrong*. Transcript counters: tool calls by name, tool-result bytes, `is_error`, `can't open file`, duplicate `Read`s, compactions and the share of calls in the 15 minutes after one (the re-orientation tax).

Install: `claude plugin install` from your marketplace, or `claude --plugin-dir /path/to/harness-core`.
Requires git and python3. Verified on **2.1.311** and **2.1.88** (14.12): `claude plugin validate` passes on both, and live E2E (`tests/e2e/run.sh`) passes on both (`FAIL,FAIL,FAIL,GAVE_UP` then `PASS`); unit tests: 139, OK (14.12); 164, OK (15.12, on 2.1.311).
Earlier the hooks file was rejected on 2.1.88 (`Registered 0 hooks`: the plugin loaded but the guards were dead) because of the `PostToolBatch` key; removing that hook restored 2.1.88 compatibility. `PreCompact` is not exercised by the E2E scenarios, so it stays unverified on 2.1.88. Kill switch: `HARNESS_GATE=0`. Tests: `python3 -m unittest discover -s tests`.
Local model server: see `examples/local-server.settings.example.json` and pass it with `--settings`.

Strata / Qwen3.8-Flash-Next profile (the only model profile in this repo): `examples/strata.settings.example.json`
(`effortLevel: medium`, `CLAUDE_CODE_MAX_CONTEXT_TOKENS=131072`, `DISABLE_1M_CONTEXT=1`, `AUTOCOMPACT_PCT_OVERRIDE=70`,
`ENABLE_TOOL_SEARCH=false`, `HARNESS_LOOP_SAME_N=3`, `permissions.deny` = 14 background tools) plus the server-side
model options in `examples/strata-qwen38fn.model.example.json`. `Qwen4` is not described here.
