import json, os, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FASTCHECK = os.path.join(ROOT, "scripts", "fastcheck.py")


def sh(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


def clean_env(**extra):
    e = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE_"))}
    e.update(extra)
    return e


class Base(unittest.TestCase):
    """tmp repo with a .harness/fastmap.json: src/*.py -> tests/test_a.py."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        sh(self.root, "git", "init", "-q")
        sh(self.root, "git", "config", "user.email", "t@t")
        sh(self.root, "git", "config", "user.name", "t")
        self.write("src/a.py", "x = 1\n")
        self.write("tests/test_a.py", "import os, sys, unittest\n"
                                      "sys.path.insert(0, os.path.join(os.path.dirname(__file__), \"..\", \"src\"))\n"
                                      "import a  # the mapped test must actually import the source\n"
                                      "class T(unittest.TestCase):\n"
                                      "    def test_ok(self):\n        self.assertIsInstance(a.x, int)\n")
        os.makedirs(os.path.join(self.root, ".harness"), exist_ok=True)
        self.write(".harness/fastmap.json", json.dumps({"src/*.py": ["tests/test_a.py"]}))
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "init")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def run_fast(self, **env):
        e = clean_env(CLAUDE_PROJECT_DIR=self.root, **(env or {}))
        r = subprocess.run([sys.executable, FASTCHECK],
                           input=json.dumps({"hook_event_name": "PostToolBatch", "session_id": "s1",
                                             "cwd": self.root, "tool_calls": []}),
                           capture_output=True, text=True, env=e)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def records(self):
        p = os.path.join(self.root, ".harness", "state", "fast.jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(l) for l in f if l.strip()]

    def statuses(self):
        return [r["status"] for r in self.records()]


class FastCheckTests(Base):
    def test_first_run_fingerprints_without_testing(self):
        out = self.run_fast()
        self.assertEqual(out.strip(), "")  # FAST_INIT carries no model text
        self.assertEqual(self.statuses(), ["FAST_INIT"])

    def test_no_change_skips(self):
        self.run_fast()
        out = self.run_fast()
        self.assertEqual(out.strip(), "")
        self.assertEqual(self.statuses(), ["FAST_INIT"])  # no new record

    def test_bash_change_is_detected_and_passes(self):
        self.run_fast()
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")  # change made via Bash, no tool_calls in payload
        out = self.run_fast()
        self.assertIn("FAST_PASS", out)
        rec = json.loads(out)["hookSpecificOutput"]
        self.assertEqual(rec["hookEventName"], "PostToolBatch")
        self.assertIn("additionalContext", rec)
        recs = self.records()
        self.assertEqual(recs[-1]["status"], "FAST_PASS")
        self.assertEqual(recs[-1]["changed"], ["src/a.py"])

    def test_new_content_triggers_new_check(self):
        self.run_fast()
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")
        self.run_fast()
        sh(self.root, "sed", "-i", "s/2/3/", "src/a.py")
        self.run_fast()
        self.assertEqual(self.statuses(), ["FAST_INIT", "FAST_PASS", "FAST_PASS"])

    def test_failing_test_gives_fast_fail_not_silence(self):
        self.run_fast()
        self.write("src/a.py", "import no_such_module_xyz\n")
        out = self.run_fast()
        self.assertIn("FAST_FAIL", out)
        recs = self.records()
        self.assertEqual(recs[-1]["status"], "FAST_FAIL")
        self.assertIn("reason", recs[-1])  # output tail must be recorded

    def test_unknown_source_is_fast_unavailable(self):
        self.run_fast()
        self.write("src/other.zz", "anything\n")
        out = self.run_fast()
        self.assertIn("FAST_UNAVAILABLE", out)
        recs = self.records()
        self.assertEqual(recs[-1]["status"], "FAST_UNAVAILABLE")
        self.assertEqual(recs[-1]["reason"], "unmapped")
        self.assertIn("src/other.zz", recs[-1]["unmapped"])

    def test_timeout_is_never_pass(self):
        self.write("tests/test_a.py", "import unittest, time\n"
                                      "class T(unittest.TestCase):\n"
                                      "    def test_slow(self):\n        time.sleep(30)\n")
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "slow")
        self.run_fast()  # re-fingerprint
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")
        out = self.run_fast(HARNESS_FASTCHECK_TIMEOUT="1")
        self.assertIn("FAST_UNAVAILABLE", out)
        self.assertNotIn("FAST_PASS", out)
        self.assertIn("timeout", self.records()[-1]["reason"])

    def test_gate_state_is_never_touched(self):
        self.run_fast()
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")
        self.run_fast()
        gate_state = os.path.join(self.root, ".harness", "state")
        self.assertFalse(os.path.exists(os.path.join(gate_state, "gate.json")))
        self.assertFalse(os.path.exists(os.path.join(gate_state, "gate.jsonl")))

    def test_parallel_sessions_do_not_corrupt_fast_jsonl(self):
        self.run_fast()
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")
        envs = [clean_env(CLAUDE_PROJECT_DIR=self.root) for _ in range(2)]
        procs = [subprocess.Popen([sys.executable, FASTCHECK], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True, env=e) for e in envs]
        for p in procs:
            p.communicate(json.dumps({"hook_event_name": "PostToolBatch", "session_id": "s1",
                                      "cwd": self.root, "tool_calls": []}))
        # every line must still parse as one JSON object (no interleaving)
        p = os.path.join(self.root, ".harness", "state", "fast.jsonl")
        with open(p, encoding="utf-8") as f:
            lines = [l for l in f if l.strip()]
        for l in lines:
            json.loads(l)
        self.assertGreaterEqual(len(lines), 2)

    def test_map_change_triggers_full_default_map(self):
        # a changed test file runs itself even without a fastmap entry
        self.run_fast()
        self.write("tests/test_extra.py", "import unittest\n"
                                          "class E(unittest.TestCase):\n"
                                          "    def test_e(self):\n        self.assertTrue(True)\n")
        out = self.run_fast()
        self.assertIn("FAST_PASS", out)
        self.assertIn("tests/test_extra.py", self.records()[-1]["tests"])


class SeedByStartTests(Base):
    """SessionStart seeds the snapshot: the very first batch change is detected without FAST_INIT."""

    def test_start_seeds_so_first_change_is_caught(self):
        start = os.path.join(ROOT, "scripts", "start.py")
        subprocess.run([sys.executable, start],
                       input=json.dumps({"session_id": "s1", "source": "startup", "cwd": self.root}),
                       capture_output=True, text=True,
                       env=clean_env(CLAUDE_PROJECT_DIR=self.root, CLAUDE_PLUGIN_ROOT=ROOT))
        sh(self.root, "sed", "-i", "s/1/2/", "src/a.py")  # the first change of the session
        out = self.run_fast()
        self.assertIn("FAST_PASS", out)
        self.assertNotIn("FAST_INIT", self.statuses())


if __name__ == "__main__":
    unittest.main()
