#!/usr/bin/env python3
"""The mutation closures (tests/mutate.py — not scripts/: the hook-contract test forbids orphan
non-hook scripts) are part of the gate: every mutant must stay KILLED.
Skippable with SKIP_MUTATIONS=1 while iterating (the full run costs ~2-3 min)."""
import os
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MUTATE = os.path.join(HERE, "mutate.py")


class MutationClosuresTest(unittest.TestCase):
    def test_all_mutants_killed(self):
        if os.environ.get("SKIP_MUTATIONS") == "1":
            self.skipTest("SKIP_MUTATIONS=1")
        r = subprocess.run([sys.executable, MUTATE], capture_output=True, text=True, timeout=420)
        tail = (r.stdout + r.stderr)[-2500:]
        self.assertEqual(r.returncode, 0, "mutation closures failed:\n" + tail)
        self.assertIn("mutants killed: 7/7", r.stdout)


if __name__ == "__main__":
    unittest.main()
