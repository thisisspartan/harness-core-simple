#!/usr/bin/env python3
"""SessionStart hook (every source, compact included). Plain stdout becomes context for Claude (documented).
Prints: kernel + task file + live state. Never raises."""
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import file_sha1, git, load_state, loop_same_n, project_root, save_state, tree_id  # noqa: E402

for _stream in (sys.stdin, sys.stdout):  # Claude Code speaks UTF-8 on hook stdio, whatever the locale
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASK_MAX = 4000  # hooks' own cap is 10,000 chars; stay far below it

# The kernel's digest clause, verbatim, so the rewrite below cannot silently drift from templates/kernel.md
DIGEST_CLAUSE = "delegate noisy output (>~100 lines) to `harness-core:digest` (≤20-line verdict + file path)."
LOCAL_CLAUSE = ("send noisy output to disk instead of a subagent: `mkdir -p .harness/out` first, redirect it to "
                ".harness/out/<name>.log and print `tail -n 60` of that file; use `harness-core:digest` only "
                "for >400 lines.")


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def age(secs):
    s = int(max(0, secs))
    return "%ds" % s if s < 90 else "%dm" % (s // 60) if s < 5400 else "%dh" % (s // 3600) if s < 172800 else "%dd" % (s // 86400)


def local_single_gpu():
    """True when a digest subagent would run the SAME model on the SAME GPU: it pays for a second
    full prompt (131k local context) just to return a 20-line verdict. HARNESS_LOCAL_SINGLE_GPU=1
    states it outright; otherwise compare the subagent model with the session model."""
    if os.environ.get("HARNESS_LOCAL_SINGLE_GPU") == "1":
        return True
    sub = os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL")
    session_model = os.environ.get("ANTHROPIC_MODEL")
    return bool(sub and session_model and sub == session_model)


def last_gate(root):
    lines = (read(os.path.join(root, ".harness", "state", "gate.jsonl")) or "").splitlines()
    for line in reversed(lines):
        try:
            r = json.loads(line)
            return "%s %s ago" % (r["result"], age(time.time() - r["ts"]))
        except (ValueError, KeyError, TypeError):
            continue
    return "none yet"


def main():
    try:
        payload = json.load(sys.stdin)
        payload = payload if isinstance(payload, dict) else {}
    except Exception:
        payload = {}
    root = project_root(payload)
    out = []
    kernel = read(os.path.join(PLUGIN_ROOT, "templates", "kernel.md"))
    digest_rule = "subagent"
    if kernel:
        if local_single_gpu() and DIGEST_CLAUSE in kernel:
            kernel = kernel.replace(DIGEST_CLAUSE, LOCAL_CLAUSE)
            digest_rule = "local disk (same model on the same GPU: no 2nd full prompt for a verdict)"
        out.append(kernel.strip())
    task = read(os.path.join(root, ".harness", "task.md"))
    if task is not None:
        if len(task) > TASK_MAX:
            task = task[:TASK_MAX] + "\n[truncated: Read .harness/task.md for the rest]"
        out.append("--- .harness/task.md ---\n" + task.strip())
    branch = (git(root, "symbolic-ref", "--short", "HEAD")
              or git(root, "rev-parse", "--abbrev-ref", "HEAD")
              or b"no-git").decode("utf-8", "replace").strip()
    dirty = len((git(root, "status", "--porcelain", "--", ".", ":(exclude).harness") or b"").splitlines())
    verify_path = os.path.join(root, ".harness", "verify")
    if not os.path.isfile(verify_path):
        gate_desc = "OFF (no .harness/verify; run /harness-core:harness-init)"
    elif not os.access(verify_path, os.X_OK):
        gate_desc = "OFF (.harness/verify is not executable: chmod +x)"
    else:
        gate_desc = ".harness/verify"
    out.append("--- state ---\nbranch=%s dirty_files=%d source=%s plugin_root=%s loop_same_n=%d\n"
               "verify gate: %s; last gate result: %s\ndigest rule: %s"
               % (branch, dirty, payload.get("source", "?"), PLUGIN_ROOT, loop_same_n(),
                  gate_desc, last_gate(root), digest_rule))
    print("\n\n".join(out))
    sess, tree = payload.get("session_id"), tree_id(root)
    if sess and tree:  # tree at session start: the gate skips a session that changed nothing
        st = load_state(root)
        base = st.setdefault("base", {})
        if sess not in base:
            base[sess] = tree
            # tree_id() ignores .harness/, so the verify script itself is fingerprinted separately:
            # a verify created or edited mid-session must not look like 'nothing changed'.
            st.setdefault("base_verify", {})[sess] = file_sha1(os.path.join(root, ".harness", "verify"))
            save_state(root, st)


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        pass
    sys.exit(0)
