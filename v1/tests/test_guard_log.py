#!/usr/bin/env python3
"""Tests for guard intervention logging (.harness/state/guard.jsonl), added on main @ b009b62:
- lib.log_guard writes only when <root>/.harness/ already exists, and never raises;
- loop_guard logs deny/deny/stop for a blocked cycle and for a repeated no-op Edit.
Hooks are run with HARNESS_*/CLAUDE_* stripped from the environment, so results do not depend on
the caller's env (defaults apply: SAME_N=8, STOP_BLOCKS=3)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)


def clean_env(tmp):
    """Strip every HARNESS_*/CLAUDE_* override (incl. CLAUDE_PROJECT_DIR, which would win over
    payload cwd in lib.project_root) and point TMPDIR at a private dir for the hooks' own state."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HARNESS_", "CLAUDE_")) and k != "TMPDIR"}
    return {**env, "TMPDIR": tmp}


def run_hook(script, payload, env):
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, script)],
                          input=json.dumps(payload), capture_output=True, text=True, env=env)


def read_guard(project):
    p = os.path.join(project, ".harness", "state", "guard.jsonl")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


class GuardLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="guard-")
        self.home = os.path.join(self.tmp, "tmp")
        os.makedirs(self.home)  # must exist: otherwise tempfile.gettempdir() falls back to /tmp
        # and the hooks' per-session state leaks from one test run into the next
        self.env = clean_env(self.home)

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def project(self, with_harness=True):
        p = os.path.join(self.tmp, "proj%d" % len(os.listdir(self.tmp)))
        os.makedirs(p)
        if with_harness:
            os.makedirs(os.path.join(p, ".harness"))
        return p

    def pretool_bash(self, project, sid, cmd):
        return {"cwd": project, "session_id": sid, "hook_event_name": "PreToolUse",
                "tool_name": "Bash", "tool_input": {"command": cmd}}

    def test_clean_calls_silent_then_blocked_cycle(self):
        """7 identical Bash calls are allowed (SAME_N=8); 8th/9th/10th are deny, deny, stop."""
        p, sid = self.project(), "s-cycle"
        for _ in range(7):
            r = run_hook("loop_guard.py", self.pretool_bash(p, sid, "ls"), self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(read_guard(p), "clean calls must not create guard.jsonl")
        for _ in range(3):
            run_hook("loop_guard.py", self.pretool_bash(p, sid, "ls"), self.env)
        recs = read_guard(p)
        self.assertEqual([r["action"] for r in recs], ["deny", "deny", "stop"])
        self.assertEqual({r["guard"] for r in recs}, {"loop_guard"})
        self.assertEqual({r["tool"] for r in recs}, {"Bash"})
        self.assertEqual({r["agent"] for r in recs}, {"main"})
        self.assertTrue(all(r["session"] == sid and r["ts"] for r in recs))

    def test_repeated_noop_edit(self):
        """old_string == new_string 3 times -> deny, deny, stop, tool=Edit, reason=noop_edit."""
        p, sid = self.project(), "s-noop"
        inp = {"file_path": os.path.join(p, "a.txt"), "old_string": "x", "new_string": "x"}
        for _ in range(3):
            run_hook("loop_guard.py", {"cwd": p, "session_id": sid, "hook_event_name": "PreToolUse",
                                       "tool_name": "Edit", "tool_input": inp}, self.env)
        recs = read_guard(p)
        self.assertEqual([r["action"] for r in recs], ["deny", "deny", "stop"])
        self.assertEqual({r["reason"] for r in recs}, {"noop_edit"})
        self.assertEqual({r["tool"] for r in recs}, {"Edit"})

    def test_no_harness_dir_nothing_written(self):
        """loop_guard fires in a folder without .harness/ -> no .harness/ created, nothing logged."""
        p, sid = self.project(with_harness=False), "s-none"
        for _ in range(10):
            run_hook("loop_guard.py", self.pretool_bash(p, sid, "ls"), self.env)
        self.assertIsNone(read_guard(p))
        self.assertFalse(os.path.exists(os.path.join(p, ".harness")),
                         "a folder without .harness/ must not gain one")
        self.assertEqual(sorted(os.listdir(p)), [])


if __name__ == "__main__":
    unittest.main()
