#!/usr/bin/env python3
"""SessionStart hook (every source, compact included). Plain stdout becomes context for Claude (documented).
Prints: kernel + task file + live state. Never raises."""
import datetime
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import file_sha1, git, load_state, loop_same_n, project_root, save_state, tree_id  # noqa: E402

for _stream in (sys.stdin, sys.stdout):  # Claude Code speaks UTF-8 on hook stdio, whatever the locale
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TASK_MAX = 4000  # hooks' own cap is 10,000 chars; stay far below it

# The digest line is located by a marker, not by verbatim text: editing the kernel's wording elsewhere
# must not silently disable the local-disk rewrite. A template without the marker is reported out loud.
DIGEST_MARKER = "<!--digest-->"
LOCAL_CLAUSE = ("send noisy output to disk instead of a subagent: `mkdir -p .harness/out` first, redirect it to "
                ".harness/out/<name>.log and print `tail -n 60` of that file.")
GUARD_DIR = os.path.join(tempfile.gettempdir(), "claude-loop-guard")
GUARD_PURGE_AGE = 7 * 86400  # crashed sessions leave guard state in /tmp; startup cleans what is stale


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def age(secs):
    s = int(max(0, secs))
    return "%ds" % s if s < 90 else "%dm" % (s // 60) if s < 5400 else "%dh" % (s // 3600) if s < 172800 else "%dd" % (s // 86400)


def apply_digest_rule(kernel, single=None):
    """-> (kernel_text, digest_rule). The line carrying DIGEST_MARKER is replaced by LOCAL_CLAUSE when a
    digest subagent would pay for a second full prompt on the same GPU; otherwise the marker is stripped
    so it never reaches the prompt. No marker in the template: kernel untouched, rule says so out loud.
    `single=None` resolves local_single_gpu() at call time; tests pass an explicit flag."""
    if single is None:
        single = local_single_gpu()
    if DIGEST_MARKER not in kernel:
        return kernel, "template mismatch (no <!--digest--> marker in templates/kernel.md)"
    lines = []
    for line in kernel.splitlines():
        if DIGEST_MARKER in line:
            lines.append(LOCAL_CLAUSE if single else line.replace(DIGEST_MARKER, "").rstrip())
        else:
            lines.append(line)
    return "\n".join(lines), ("local disk (same model on the same GPU: no 2nd full prompt for a verdict)"
                              if single else "subagent")


def purge_guard_dir():
    """loop_guard.py keeps state in /tmp/claude-loop-guard; abnormal exits leave files behind. Delete
    entries older than GUARD_PURGE_AGE by mtime; fresh files of running sessions are untouched. Fail open."""
    cutoff = time.time() - GUARD_PURGE_AGE
    try:
        names = os.listdir(GUARD_DIR)
    except OSError:
        return
    for name in names:
        p = os.path.join(GUARD_DIR, name)
        try:
            if os.path.getmtime(p) < cutoff:
                os.remove(p)
        except OSError:
            pass


def local_single_gpu():
    """True when a digest subagent would run the SAME model on the SAME GPU: it pays for a second
    full prompt (131k local context) just to return a 20-line verdict. HARNESS_LOCAL_SINGLE_GPU=1
    states it outright; otherwise compare the subagent model with the session model."""
    if os.environ.get("HARNESS_LOCAL_SINGLE_GPU") == "1":
        return True
    sub = os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL")
    session_model = os.environ.get("ANTHROPIC_MODEL")
    return bool(sub and session_model and sub == session_model)


def gate_errors(root):
    """Observability only (fail-open diagnostics): how often a hook exception was logged to
    .harness/state/gate_errors.jsonl, and which one was last. Never changes any blocking logic."""
    lines = (read(os.path.join(root, ".harness", "state", "gate_errors.jsonl")) or "").splitlines()
    n, last_err, last_ts = 0, None, None
    for line in lines:
        if not line.strip():
            continue
        n += 1
        try:
            r = json.loads(line)
            last_err, last_ts = r.get("error") or "?", r.get("ts")
        except ValueError:
            last_err, last_ts = "?", None
    if not n:
        return "gate_errors=0"
    when = ""
    if last_ts:
        try:
            t = datetime.datetime.strptime(last_ts, "%Y-%m-%dT%H:%M:%S%z")
            when = " last=%s %s ago" % (last_err, age(time.time() - t.timestamp()))
        except ValueError:
            when = " last=%s" % (last_err if last_err else "?")
    return "gate_errors=%d%s" % (n, when)


def last_gate(root):
    lines = (read(os.path.join(root, ".harness", "state", "gate.jsonl")) or "").splitlines()
    for line in reversed(lines):
        try:
            r = json.loads(line)
            return "%s %s ago" % (r["result"], age(time.time() - r["ts"]))
        except (ValueError, KeyError, TypeError):
            continue
    return "none yet"


def seed_fastcheck_snapshot(root):
    """Baseline of the tree at SessionStart: fastcheck.py diffs against it, so the first batch of
    changes in a session is detected even when fastcheck has no previous state (FAST_INIT would
    otherwise snapshot the tree AFTER the change). Silently skips non-harness projects."""
    try:
        if not os.path.isdir(os.path.join(root, ".harness")):
            return
        from fastcheck import list_files
        files = list_files(root)
        if files is None:
            return
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, "fastcheck.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(files, f)
        os.replace(tmp, os.path.join(d, "fastcheck.json"))
    except Exception:  # noqa: BLE001 - a seed failure must not break SessionStart
        pass


def main():
    try:
        payload = json.load(sys.stdin)
        payload = payload if isinstance(payload, dict) else {}
    except Exception:
        payload = {}
    root = project_root(payload)
    out = []
    if payload.get("source") in ("startup", None):
        purge_guard_dir()
    kernel = read(os.path.join(PLUGIN_ROOT, "templates", "kernel.md"))
    digest_rule = "subagent"
    if kernel:
        kernel, digest_rule = apply_digest_rule(kernel)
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
               "verify gate: %s; last gate result: %s; %s\ndigest rule: %s"
               % (branch, dirty, payload.get("source", "?"), PLUGIN_ROOT, loop_same_n(),
                  gate_desc, last_gate(root), gate_errors(root), digest_rule))
    print("\n\n".join(out))
    seed_fastcheck_snapshot(root)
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
