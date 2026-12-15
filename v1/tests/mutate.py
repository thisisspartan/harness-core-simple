#!/usr/bin/env python3
"""Mutation closures for the harness itself (the 15.12 audit item: the 7/7 closures of b55811e were
one-off manual work — here they are permanent). Each mutant breaks exactly one real decision in
gate.py / loop_guard.py; the targeted test class MUST fail. A survivor = the suite is blind to that
breakage. Exit 0 only if every mutant is KILLED and the unmutated sanity run is green."""
import os
import shutil
import subprocess
import sys
import tempfile

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
V1 = os.path.dirname(HERE)

# (file, old, new, what it breaks, targeted test classes)
MUTANTS = [
    ("gate.py", "if n > MAX_BLOCKS:", "if n >= MAX_BLOCKS:",
     "give-up fires one block too early", ["test_harness.CounterSplitTests"]),
    ("gate.py", 'bucket="det_fails")', 'bucket="fails")',
     "cosmetic detector blocks spend the verify budget", ["test_harness.CounterSplitTests"]),
    ("gate.py", 'pass_hit = tree == st.get("pass") and ("pass_verify" not in st or st.get("pass_verify") == vsha)',
     'pass_hit = tree == st.get("pass")',
     "editing .harness/verify no longer re-runs the gate", ["test_harness.VerifyIdentityTests"]),
    ("gate.py", "if WAIT_RE.search(status):", "if False and WAIT_RE.search(status):",
     "waiting-for-operator stops get blocked forever", ["test_harness.DetectorTaskTests"]),
    ("gate.py", "st[bucket].pop(sess, None)", "pass  # mutant: counters never cleared",
     "an allowed stop never resets the block counters", ["test_harness.CounterSplitTests"]),
    ("loop_guard.py", "n >= STOP_BLOCKS", "n >= STOP_BLOCKS + 9",
     "the guard never halts a runaway loop", ["test_guard_log.GuardLogTest"]),
    ("loop_guard.py", 'if "<<" in sub or "|" in sub or ">" in sub:', "if False:",
     "piped/redirected output is judged like a bare cat (false positives)", ["test_harness.BashCatTests"]),
]

ALL_CLASSES = sorted({c for _, _, _, _, cs in MUTANTS for c in cs})


def copy_v1(dst):
    for part in ("scripts", "tests", "templates"):
        shutil.copytree(os.path.join(V1, part), os.path.join(dst, part),
                        ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache"))


def run_classes(root, classes):
    r = subprocess.run([sys.executable, "-m", "unittest"] + classes,
                       cwd=os.path.join(root, "tests"), capture_output=True, text=True, timeout=300)
    return r.returncode, (r.stdout + r.stderr)


def main():
    tmp = tempfile.mkdtemp(prefix="mutate-")
    try:
        root = os.path.join(tmp, "v1")
        os.makedirs(root)
        copy_v1(root)
        rc, out = run_classes(root, ALL_CLASSES)
        if rc != 0:  # sanity: if the unmutated targets fail, the mutant spec is stale
            print("SANITY FAILED (targets must pass on unmutated code):\n" + out[-3000:])
            return 2
        print("sanity: %d target classes green" % len(ALL_CLASSES))
        killed = 0
        for i, (fname, old, new, breaks, classes) in enumerate(MUTANTS):
            src = os.path.join(root, "scripts", fname)
            text = open(src, encoding="utf-8").read()
            n = text.count(old)
            if n == 0:
                print("STALE MUTANT SPEC: %r not found in %s" % (old, fname))
                return 2
            with open(src, "w", encoding="utf-8") as f:
                f.write(text.replace(old, new))
            rc, out = run_classes(root, classes)
            if rc == 0:
                print("SURVIVED: %s: %s (%d occurrence(s) mutated) targets=%s\n%s"
                      % (fname, breaks, n, classes, out[-1500:]))
            else:
                killed += 1
                print("KILLED:   %s: %s" % (fname, breaks))
            shutil.rmtree(root, ignore_errors=True)  # each mutant runs on its own fresh copy
            root = os.path.join(tmp, "v1_%d" % i)
            os.makedirs(root)
            copy_v1(root)
        total = len(MUTANTS)
        print("mutants killed: %d/%d" % (killed, total))
        return 0 if killed == total else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
