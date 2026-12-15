#!/usr/bin/env python3
"""PostToolBatch hook: an external mini-oracle. After each batch of tools it compares the working
tree to the last fingerprinted snapshot (content hashes, .harness/ excluded, exactly like the gate's
tree_id idea), so changes made via Bash are detected too — tool_calls are never trusted for
detection. Changed sources are mapped to tests via an explicit map; the result goes only to
.harness/state/fast.jsonl and to additionalContext. gate.jsonl and the gate's PASS cache are never
touched: FAST_* is a signal, not a verdict.

Statuses: FAST_PASS | FAST_FAIL | FAST_UNAVAILABLE (no map entry, no tests dir, timeout, no git).
Skip: no content change since the last run -> no tests, no record, no context.
Cap: HARNESS_FASTCHECK_TIMEOUT seconds for the whole test run (default 10); a timeout is NEVER a PASS.
"""
import fnmatch
import hashlib
import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import project_root, rotate_tail, tree_id  # noqa: E402

DEFAULT_TIMEOUT = 10.0
# explicit map: repo-relative fnmatch pattern -> test files (repo-relative) to run for it
DEFAULT_MAP = [
    ("v1/scripts/gate.py", ["v1/tests/test_harness.py", "v1/tests/test_lowbit.py", "v1/tests/test_strata.py"]),
    ("v1/scripts/lib.py", ["v1/tests/test_strata.py"]),
    ("v1/scripts/loop_guard.py", ["v1/tests/test_guard_log.py", "v1/tests/test_harness.py",
                                  "v1/tests/test_lowbit.py", "v1/tests/test_metrics.py", "v1/tests/test_strata.py"]),
    ("v1/scripts/metrics.py", ["v1/tests/test_metrics.py", "v1/tests/test_strata.py"]),
    ("v1/scripts/precompact.py", ["v1/tests/test_strata.py"]),
    ("v1/scripts/start.py", ["v1/tests/test_harness.py", "v1/tests/test_strata.py"]),
    ("v1/scripts/stopdiag.py", ["v1/tests/test_harness.py", "v1/tests/test_strata.py"]),
    ("v1/scripts/fastcheck.py", ["v1/tests/test_fastcheck.py"]),
    ("v1/scripts/mutate.py", ["v1/tests/test_mutations.py"]),
    ("v1/hooks/hooks.json", ["v1/tests/test_harness.py", "v1/tests/test_strata.py"]),
]
EXCLUDE = (".git/", ".harness/")


def sha1(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None


def git(root, *args):
    try:
        r = subprocess.run(["git"] + list(args), cwd=root, capture_output=True)
        if r.returncode != 0:
            return None
        return r.stdout
    except OSError:
        return None


def list_files(root):
    tracked = git(root, "ls-files", "-z")
    untracked = git(root, "ls-files", "-o", "--exclude-standard", "-z")
    if tracked is None or untracked is None:
        return None
    out = {}
    for blob in (tracked + b"\0" + untracked).split(b"\0"):
        rel = blob.decode(errors="replace")
        if not rel or rel.startswith(EXCLUDE):
            continue
        out[rel] = sha1(os.path.join(root, rel))
    return out


def load_map(root):
    entries = list(DEFAULT_MAP)
    p = os.path.join(root, ".harness", "fastmap.json")
    try:
        with open(p, encoding="utf-8") as f:
            proj = json.load(f)
        if isinstance(proj, dict):  # project entries win over the defaults
            entries = [(k, v) for k, v in proj.items() if isinstance(v, list)] + entries
    except (OSError, ValueError):
        pass
    return entries


def select_tests(changed, entries):
    tests, unmapped = [], []
    for rel in changed:
        hit = False
        base = os.path.basename(rel)
        if rel.endswith(".py") and base.startswith("test_"):  # a changed test runs itself
            tests.append(rel)
            hit = True
        for pattern, tfiles in entries:
            if fnmatch.fnmatch(rel, pattern):
                tests.extend(tfiles)
                hit = True
        if not hit:
            unmapped.append(rel)
    return sorted(set(tests)), unmapped


def run_tests(root, tests, cap):
    """Returns (ok, log_tail, secs, timed_out)."""
    t0 = time.time()
    tail, timed = [], False
    for rel in tests:
        left = cap - (time.time() - t0)
        if left <= 0:
            timed = True
            break
        d, name = os.path.dirname(rel) or ".", os.path.basename(rel)
        try:
            r = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", d, "-p", name],
                               cwd=root, capture_output=True, text=True, timeout=left)
            if r.returncode != 0:
                tail.append("%s rc=%d\n%s" % (rel, r.returncode, (r.stdout + r.stderr)[-800:]))
        except subprocess.TimeoutExpired:
            tail.append("%s TIMEOUT after %.1fs" % (rel, left))
            timed = True
            break
    return (not tail and not timed), "\n".join(tail)[-1200:], time.time() - t0, timed


def emit(root, rec, model_text):
    d = os.path.join(root, ".harness", "state")
    os.makedirs(d, exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=False) + "\n").encode()
    fd = os.open(os.path.join(d, "fast.jsonl"), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    try:
        os.write(fd, line)  # one write < PIPE_BUF: parallel sessions cannot interleave a record
    finally:
        os.close(fd)
    rotate_tail(os.path.join(d, "fast.jsonl"))
    state = os.path.join(d, "fastcheck.json")
    tmp = state + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec["snapshot"], f)
        os.replace(tmp, state)
    except OSError:
        pass
    if model_text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolBatch",
                                                  "additionalContext": model_text}}))


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        payload = {}
    root = project_root(payload)
    if not os.path.isdir(os.path.join(root, ".harness")):
        return 0  # not an initialized project: silent
    if os.environ.get("HARNESS_FASTCHECK", "1") == "0":
        return 0
    cap = DEFAULT_TIMEOUT
    try:
        cap = max(1.0, float(os.environ.get("HARNESS_FASTCHECK_TIMEOUT", str(DEFAULT_TIMEOUT))))
    except ValueError:
        pass
    files = list_files(root)
    if files is None:  # git broken/absent: never pretend a verdict
        emit(root, {"ts": time.time(), "session": payload.get("session_id"), "status": "FAST_UNAVAILABLE",
                    "reason": "nogit", "snapshot": {}},
             "harness fastcheck: FAST_UNAVAILABLE (git unavailable) — only the Stop gate can verify.")
        return 0
    state_p = os.path.join(root, ".harness", "state", "fastcheck.json")
    try:
        with open(state_p, encoding="utf-8") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        prev = None
    if prev is None:  # first sighting of this tree: fingerprint it, run nothing
        emit(root, {"ts": time.time(), "session": payload.get("session_id"), "status": "FAST_INIT",
                    "snapshot": files}, None)
        return 0
    changed = sorted(p for p, h in files.items() if prev.get(p) != h)
    changed += sorted(p for p in prev if p not in files)
    if not changed:
        return 0  # same fingerprint: skip, no record
    tests, unmapped = select_tests(changed, load_map(root))
    fp = tree_id(root)
    if not tests:
        emit(root, {"ts": time.time(), "session": payload.get("session_id"), "fp": fp,
                    "status": "FAST_UNAVAILABLE", "reason": "unmapped", "changed": changed,
                    "unmapped": unmapped, "snapshot": files},
             "harness fastcheck: FAST_UNAVAILABLE — changed files have no test map entry: %s"
             % ", ".join(unmapped[:8]))
        return 0
    ok, tail, secs, timed = run_tests(root, tests, cap)
    if timed:
        status, note = "FAST_UNAVAILABLE", "timeout after %.1fs (a timeout is never a PASS)" % secs
    elif ok:
        status, note = "FAST_PASS", ""
    else:
        status, note = "FAST_FAIL", tail
    rec = {"ts": time.time(), "session": payload.get("session_id"), "fp": fp, "status": status,
           "changed": changed, "tests": tests, "unmapped": unmapped, "secs": round(secs, 2),
           "snapshot": files}
    if note:
        rec["reason"] = note
    emit(root, rec, "harness fastcheck: %s (%d tests, %.1fs)%s" % (
        status, len(tests), secs, (": " + note[:900]) if note else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
