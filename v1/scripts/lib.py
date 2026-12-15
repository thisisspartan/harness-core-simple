"""Shared helpers: project root, tree identity, small JSON state file."""
import hashlib
import json
import os
import subprocess
import time

EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"  # git's empty tree: lets a repo without commits work


def project_root(payload):
    return os.environ.get("CLAUDE_PROJECT_DIR") or payload.get("cwd") or os.getcwd()


SAME_N_DEFAULT = 8  # settings examples set 3 for the local Strata profile


def loop_same_n():
    """HARNESS_LOOP_SAME_N, fail-open to the default: loop_guard.py blocks at this many identical
    calls, and start.py prints the same value, so both must read it the same way."""
    try:
        return max(2, int(os.environ.get("HARNESS_LOOP_SAME_N", str(SAME_N_DEFAULT))))
    except ValueError:
        return SAME_N_DEFAULT


def git(root, *args):
    try:
        r = subprocess.run(["git", "-C", root, *args], capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 else None


def tree_id(root):
    """Cheap identity of the working tree, used ONLY to skip a redundant run.
    Hashes HEAD commit + changed tracked/untracked files (mode+size+mtime_ns plus a SHA-256 of the
    content, no diff generated);
    submodules are fingerprinted recursively. .harness/ is excluded. None = not a git repo."""
    if git(root, "rev-parse", "--git-dir") is None:
        return None
    head_sha = git(root, "rev-parse", "-q", "--verify", "HEAD")
    base = "HEAD" if head_sha is not None else EMPTY_TREE
    tracked = git(root, "diff", base, "--relative", "--name-only", "-z", "--", ".", ":(exclude).harness")
    untracked = git(root, "ls-files", "-o", "--exclude-standard", "-z")
    if tracked is None or untracked is None:
        return None
    h = hashlib.sha1((head_sha or b"no-head").strip() + b"\0")
    for f in sorted(set(tracked.split(b"\0")) | set(untracked.split(b"\0"))):
        if not f or f == b".harness" or f.startswith(b".harness/"):
            continue
        path = os.path.join(root, os.fsdecode(f))
        if os.path.isdir(path) and not os.path.islink(path):  # a submodule work tree
            h.update(f + b"\0" + (tree_id(path) or "-").encode() + b"\0")
            continue
        try:
            st = os.lstat(path)
        except OSError:
            h.update(f + b"\0gone\0")
            continue
        meta = b"%d:%d:%d" % (st.st_mode, st.st_size, st.st_mtime_ns)
        # mode+size+mtime_ns is NOT a content fingerprint: cp -p, archive extraction and os.utime(ns=)
        # can keep both while the bytes change, so the content is hashed too (chunked: only the files
        # the diff lists). An unreadable file falls back to metadata-only: tree_id stays a usable key.
        try:
            ch = hashlib.sha256()
            with open(path, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 16), b""):
                    ch.update(chunk)
            meta += b":" + ch.hexdigest().encode()
        except OSError:
            meta += b":unreadable"
        h.update(f + b"\0" + meta + b"\0")
    return h.hexdigest()


def file_sha1(path):
    """Content identity of a single file (`.harness/verify`), used because tree_id() deliberately
    excludes .harness/. Fail-open: a missing or unreadable file returns None."""
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None


def state_path(root):
    return os.path.join(root, ".harness", "state", "gate.json")


def load_state(root):
    try:
        with open(state_path(root), encoding="utf-8") as f:
            s = json.load(f)
        return s if isinstance(s, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(root, state):
    for key in ("base", "fails", "det_fails", "base_verify"):
        m = state.get(key)
        if isinstance(m, dict) and len(m) > 50:
            for k in list(m)[:-50]:
                del m[k]
    p = state_path(root)
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(tmp, p)
    except OSError:
        pass


def rotate_tail(path, keep=2000, max_bytes=1 << 20):
    """Step 2: a JSONL log over 1 MiB keeps its last `keep` lines (temp file + rename). Never raises."""
    try:
        if os.path.getsize(path) <= max_bytes:
            return
        with open(path, "rb") as f:
            lines = f.read().splitlines(True)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.writelines(lines[-keep:])
        os.replace(tmp, path)
    except OSError:
        pass


def log_guard(payload, guard, action, reason, tool=None):
    """One JSONL line per loop_guard intervention in .harness/state/guard.jsonl.
    Only for projects that already have .harness/ — in a folder without it nothing is created.
    `action`: deny | stop | hint. Fail-open: a logging failure must never break or exit the hook."""
    try:
        root = project_root(payload)
        if not os.path.isdir(os.path.join(root, ".harness")):
            return
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "guard.jsonl")
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "session": payload.get("session_id"),
               "agent": payload.get("agent_id") or "main",
               "tool": tool if tool is not None else payload.get("tool_name"),
               "guard": guard, "action": action, "reason": reason}
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        rotate_tail(p)
    except Exception:  # noqa: BLE001 - a guard's log is diagnostics, not control flow
        pass


def log(root, rec):
    try:
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "gate.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(dict(rec, ts=time.time())) + "\n")
    except OSError:
        pass
