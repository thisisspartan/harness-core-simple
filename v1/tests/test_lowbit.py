#!/usr/bin/env python3
"""Tests for the low-bit guard patch (72d9777) as re-applied on main @ 4072366:
loop_guard.py cycles of length 2..4 + STOP_BLOCKS=3 (`continue: False`) + counted no-op Edit.
All hooks must fail open (exit 0) on anything they cannot parse."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)


def clean_env(**extra):
    """HARNESS_*/CLAUDE_* from a live session (HARNESS_LOOP_SAME_N=3) must not leak into the hooks."""
    e = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE_"))}
    e.update(extra)
    return e


def run_hook(script, payload, env=None):
    # cwd must not be the real repo: payloads here carry no "cwd", so project_root() falls back to
    # os.getcwd() and the hook would log deny/stop lines into the real .harness/state/guard.jsonl
    env = clean_env(**(env or {}))
    cwd = env.get("TMPDIR") or None
    return subprocess.run([sys.executable, os.path.join(SCRIPTS, script)],
                          input=json.dumps(payload), capture_output=True, text=True,
                          env=env, cwd=cwd)


def bash(cmd, sid):
    return {"session_id": sid, "tool_name": "Bash", "tool_input": {"command": cmd}}


class LoopCycleTest(unittest.TestCase):
    """PERIODS=(2,3,4), PAIR_CYCLES=3, STOP_BLOCKS=3."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lb-loop-")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def env(self, **extra):
        return {"TMPDIR": self.tmp, "HARNESS_LOOP_SAME_N": "3", **extra}

    def drive(self, cmds, sid):
        """Feed the calls; return (first_block_index, first_block_result, last_result)."""
        first, first_p, res = None, None, None
        for i, c in enumerate(cmds, 1):
            p = run_hook("loop_guard.py", bash(c, sid), env=self.env())
            res = p
            if p.returncode == 2 and first is None:
                first, first_p = i, p
        return first, first_p, res

    def test_cycle_of_3_calls_blocked(self):
        first, p, _ = self.drive(["echo a", "echo b", "echo c"] * 3, "c3")
        self.assertEqual(first, 9, "3 cycles of length 3 must block on the 9th call")
        self.assertIn("3 cycles of length 3", p.stderr)

    def test_cycle_of_4_calls_blocked(self):
        first, _, _ = self.drive(["echo a", "echo b", "echo c", "echo d"] * 3, "c4")
        self.assertEqual(first, 12, "3 cycles of length 4 must block on the 12th call")

    def test_rotating_cycle_stopped_with_continue_false(self):
        # A,B x3 -> block 1; the model ignores it and rotates on -> blocks 2 and 3 stop the loop
        first, _, last = self.drive(["echo a", "echo b"] * 8, "rot")
        self.assertEqual(first, 6)
        out = json.loads(last.stdout)
        self.assertEqual(last.returncode, 0)
        self.assertIs(out["continue"], False)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("blocked", out["stopReason"])
        # guard state is cleared so the next run in the session starts clean.
        # The flock lock file stays: it holds no state, and unlinking it while another guard waits on
        # it would reintroduce the race (a fresh open() then locks a different inode). See D2 (16.12).
        files = [f for f in os.listdir(os.path.join(self.tmp, "claude-loop-guard")) if not f.endswith(".lock")]
        self.assertEqual(files, [])

    def test_third_ignored_block_stopped(self):
        first, _, last = self.drive(["echo x"] * 5, "same")  # SAME_N=3 -> blocks on 3rd, 4th, 5th
        self.assertEqual(first, 3)
        self.assertEqual(last.returncode, 0)
        out = json.loads(last.stdout)
        self.assertIs(out["continue"], False)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_different_call_resets_block_count(self):
        first, _, last = self.drive(["echo a", "echo b"] * 8, "reset")
        self.assertEqual(first, 6, "the rotating cycle must stop on the 3rd consecutive block")
        self.assertIn('"continue": false', last.stdout.lower())
        p = run_hook("loop_guard.py", bash("git diff", "reset"), env=self.env())
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        # the same cycle starts again from block 1/3, not from 2/3
        first2, last2, _ = self.drive(["echo a", "echo b"] * 6, "reset")
        self.assertEqual(first2, 6)
        self.assertIn("block 1/3", last2.stderr)  # first block after the reset counts from 1

    def test_real_workflow_edit_pytest_gitdiff_passes(self):
        """`edit %d -> pytest -> git diff` (the shape of the low-bit session) must never be blocked:
        the edits differ, so the tail is not a clean period-3 cycle. The cycle guard is not a
        substitute for real progress — identical calls are caught by the same_loop branch instead."""
        seq = []
        for i in range(1, 5):
            seq.append(("Edit", {"file_path": "v1/scripts/gate.py", "old_string": f"a{i}", "new_string": f"b{i}"}))
            seq.append(("Bash", {"command": "python3 -m pytest -q"}))
            seq.append(("Bash", {"command": "git diff --check"}))
        for name, inp in seq:
            p = run_hook("loop_guard.py", {"session_id": "flow", "tool_name": name, "tool_input": inp},
                         env=self.env())
            self.assertEqual((p.returncode, p.stderr), (0, ""), (name, inp["command"] if name == "Bash" else inp))

    def test_gate_off_never_intervenes(self):
        p = run_hook("loop_guard.py", bash("echo a", "gateoff"), env=self.env(HARNESS_GATE="0"))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))


class NoopEditLoopTest(unittest.TestCase):
    """The 72d9777 hole: no-op Edit was a 1-shot deny that a model could repeat forever."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lb-noop-")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def noop(self, sid="noop"):
        return {"session_id": sid, "tool_name": "Edit",
                "tool_input": {"file_path": "a.py", "old_string": "x", "new_string": "x"}}

    def test_first_two_denied_third_stops(self):
        for i in (1, 2):
            p = run_hook("loop_guard.py", self.noop(), env={"TMPDIR": self.tmp})
            out = json.loads(p.stdout)
            self.assertEqual(p.returncode, 0, i)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny", i)
            self.assertNotIn("continue", out, i)
        p = run_hook("loop_guard.py", self.noop(), env={"TMPDIR": self.tmp})
        out = json.loads(p.stdout)
        self.assertEqual(p.returncode, 0)
        self.assertIs(out["continue"], False)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("no-op Edit", out["stopReason"])

    def test_noop_edits_alternating_between_files_stop_on_third(self):
        """A,B,A no-op Edits on different files are one loop (the key must not depend on the file)."""
        def noop_on(path):
            return {"session_id": "noop", "tool_name": "Edit",
                    "tool_input": {"file_path": path, "old_string": "x", "new_string": "x"}}
        outs = [json.loads(run_hook("loop_guard.py", noop_on(f), env={"TMPDIR": self.tmp}).stdout)
                for f in ("a.py", "b.py", "a.py")]
        self.assertNotIn("continue", outs[0])
        self.assertNotIn("continue", outs[1])
        self.assertIs(outs[2]["continue"], False)

    def test_interleaved_loop_and_noop_blocks_share_one_counter(self):
        """Alternating a cycle/identical-call loop with no-op Edits must still reach STOP (one counter)."""
        env = {"TMPDIR": self.tmp, "HARNESS_LOOP_SAME_N": "3"}
        seq = [bash("echo a", "il") for _ in range(3)]
        for _ in range(6):
            seq += [self.noop("il"), bash("echo a", "il")]
        stopped = None
        for i, p in enumerate(seq):
            r = run_hook("loop_guard.py", p, env=env)
            if r.stdout.strip() and json.loads(r.stdout).get("continue") is False:
                stopped = i
                break
        self.assertIsNotNone(stopped, "no STOP in %d interleaved calls" % len(seq))
        self.assertLessEqual(stopped, 6)

    def test_other_call_resets_noop_count(self):
        run_hook("loop_guard.py", self.noop(), env={"TMPDIR": self.tmp})
        run_hook("loop_guard.py", self.noop(), env={"TMPDIR": self.tmp})
        run_hook("loop_guard.py", bash("echo move", "noop"), env={"TMPDIR": self.tmp})
        p = run_hook("loop_guard.py", self.noop(), env={"TMPDIR": self.tmp})
        out = json.loads(p.stdout)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("continue", out, "a real call in between must restart the no-op count")
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_agent_isolation_for_noop(self):
        for _ in range(3):
            run_hook("loop_guard.py", {**self.noop(), "agent_id": "agentA"}, env={"TMPDIR": self.tmp})
        p = run_hook("loop_guard.py", {**self.noop(), "agent_id": "agentB"}, env={"TMPDIR": self.tmp})
        out = json.loads(p.stdout)
        self.assertNotIn("continue", out, "agentB has its own block counter")


if __name__ == "__main__":
    unittest.main()
