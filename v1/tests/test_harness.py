import json, os, shutil, subprocess, sys, tempfile, time, unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GATE = os.path.join(ROOT, "scripts", "gate.py")
START = os.path.join(ROOT, "scripts", "start.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import gate  # noqa: E402
from gate import MAX_BLOCKS  # noqa: E402  the tests must use the gate's own cap


def sh(cwd, *cmd):
    subprocess.run(cmd, cwd=cwd, check=True, capture_output=True)


def clean_env(**extra):
    """A live session sets HARNESS_LOOP_SAME_N=3 (and other HARNESS_*/CLAUDE_* vars); hooks must be run
    without them so the suite gives the same result inside the harness and outside it. Explicit
    overrides in `extra` (HARNESS_GATE, HARNESS_VERIFY_TIMEOUT, ...) are applied after the strip."""
    e = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE_"))}
    e.update(extra)
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        sh(self.root, "git", "init", "-q")
        sh(self.root, "git", "config", "user.email", "t@t")
        sh(self.root, "git", "config", "user.name", "t")
        self.write("a.txt", "1")
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "init")
        os.makedirs(os.path.join(self.root, ".harness"))
        self.counter = os.path.join(self.root, "runs.txt")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, rel, text):
        p = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def verify(self, body):
        p = self.write(".harness/verify", "#!/usr/bin/env bash\necho x >> '%s'\n%s\n" % (self.counter, body))
        os.chmod(p, 0o755)

    def runs(self):
        if not os.path.exists(self.counter):
            return 0
        with open(self.counter) as f:
            return len(f.read().split())

    def call(self, script, payload=None, env=None, raw=None):
        e = clean_env(CLAUDE_PROJECT_DIR=self.root, **(env or {}))
        r = subprocess.run([sys.executable, script], input=raw if raw is not None else json.dumps(payload or {}),
                           capture_output=True, text=True, env=e)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def gate(self, sess="s1", **kw):
        out = self.call(GATE, {"session_id": sess}, **kw)
        return json.loads(out) if out.strip() else None

    def base(self):
        with open(os.path.join(self.root, ".harness/state/gate.json")) as f:
            return json.load(f)["base"]["s1"]

    def start(self, sess="s1", source="startup"):
        return self.call(START, {"session_id": sess, "source": source})


class GateTests(Base):
    def test_no_verify_is_noop(self):
        self.write("a.txt", "2")
        self.assertIsNone(self.gate())

    def test_not_executable_warns_and_is_off(self):
        self.write(".harness/verify", "#!/bin/sh\nexit 1\n")
        self.write("a.txt", "2")
        self.assertIn("not executable", self.gate()["systemMessage"])

    def test_pass_allows_and_is_not_rerun_on_same_tree(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")
        self.assertIsNone(self.gate())
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), 1)

    def test_fail_blocks_with_tail(self):
        self.verify("echo BOOM; exit 3")
        self.start()
        self.write("a.txt", "2")
        r = self.gate()
        self.assertEqual(r["decision"], "block")
        self.assertIn("exited 3", r["reason"])
        self.assertIn("BOOM", r["reason"])
        self.assertIn("attempt 1/3", r["reason"])

    def test_gives_up_after_three_blocks(self):
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        for i in (1, 2, 3):
            self.assertEqual(self.gate()["decision"], "block")
        self.assertIn("gave up", self.gate()["systemMessage"])

    def test_session_without_changes_does_not_run(self):
        self.verify("exit 1")
        self.write("a.txt", "dirty-before-session")
        self.start()
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), 0)

    def test_change_after_pass_reruns(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2"); self.gate()
        self.write("a.txt", "3"); self.gate()
        self.assertEqual(self.runs(), 2)

    def test_untracked_file_counts_as_change(self):
        self.verify("exit 0")
        self.start()
        self.write("new.txt", "x")
        self.gate()
        self.assertEqual(self.runs(), 1)

    def test_harness_dir_changes_are_ignored(self):
        self.verify("exit 0")
        self.start()
        self.write(".harness/task.md", "progress")
        self.gate()
        self.assertEqual(self.runs(), 0)

    def test_timeout_counts_as_failure_and_kills_group(self):
        self.verify("sleep 30")
        self.start()
        self.write("a.txt", "2")
        r = self.gate(env={"HARNESS_VERIFY_TIMEOUT": "1"})
        self.assertIn("timed out", r["reason"])

    def test_kill_switch(self):
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        self.assertIsNone(self.gate(env={"HARNESS_GATE": "0"}))

    def test_bad_timeout_env_falls_back_and_still_exits_zero(self):
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        self.assertEqual(self.gate(env={"HARNESS_VERIFY_TIMEOUT": "abc"})["decision"], "block")

    def test_cyrillic_survives_non_utf8_locale(self):
        env = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
        self.write(".harness/task.md", "# Task\nЦель: перенос Strata")
        self.verify('echo "ОШИБКА теста: ожидалось 1"; exit 1')
        out = self.call(START, {"session_id": "s1", "source": "startup"}, env=env)
        self.assertIn("Цель: перенос Strata", out)
        self.write("a.txt", "2")
        r = json.loads(self.call(GATE, {"session_id": "s1"}, env=env))
        self.assertIn("ОШИБКА теста", r["reason"])

    def test_after_give_up_a_turn_without_edits_does_not_block_again(self):
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        for _ in range(3):
            self.assertEqual(self.gate()["decision"], "block")
        self.assertIn("gave up", self.gate()["systemMessage"])
        runs = self.runs()
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), runs)
        self.write("a.txt", "3")
        self.assertEqual(self.gate()["decision"], "block")

    def test_background_process_does_not_delay_the_gate(self):
        self.verify("(sleep 20 &)\nexit 0")
        self.start()
        self.write("a.txt", "2")
        t0 = time.time()
        self.assertIsNone(self.gate())
        self.assertLess(time.time() - t0, 8)

    def test_edits_inside_a_dirty_submodule_are_seen(self):
        sub = tempfile.TemporaryDirectory()
        self.addCleanup(sub.cleanup)
        sh(sub.name, "git", "init", "-q")
        sh(sub.name, "git", "config", "user.email", "t@t")
        sh(sub.name, "git", "config", "user.name", "t")
        with open(os.path.join(sub.name, "s.txt"), "w") as f:
            f.write("s")
        sh(sub.name, "git", "add", "-A")
        sh(sub.name, "git", "commit", "-qm", "i")
        sh(self.root, "git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", sub.name, "sub")
        sh(self.root, "git", "commit", "-qm", "sm")
        self.verify("exit 0")
        self.start()
        for i in (1, 2, 3):
            self.write("sub/s.txt", "edit %d" % i)
            self.gate()
        self.assertEqual(self.runs(), 3)

    def test_large_tracked_file_does_not_disable_the_gate(self):
        self.write("a.txt", "1")
        with open(os.path.join(self.root, "big.bin"), "wb") as f:
            f.write(os.urandom(64 * 1024 * 1024))
        sh(self.root, "git", "add", "-A")
        sh(self.root, "git", "commit", "-qm", "big")
        self.verify("exit 1")
        self.start()
        with open(os.path.join(self.root, "big.bin"), "ab") as f:
            f.write(b"x")
        t0 = time.time()
        self.assertEqual(self.gate()["decision"], "block")
        self.assertLess(time.time() - t0, 5)

    def test_garbage_stdin_is_silent(self):
        self.assertEqual(self.call(GATE, raw="not json").strip(), "")

    def test_not_a_git_repo_is_off(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".harness"); os.makedirs(p)
            v = os.path.join(p, "verify")
            with open(v, "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(v, 0o755)
            r = subprocess.run([sys.executable, GATE], input="{}", capture_output=True, text=True,
                               env=clean_env(CLAUDE_PROJECT_DIR=d))
            self.assertEqual((r.returncode, r.stdout.strip()), (0, ""))

    def test_repo_without_commits_works(self):
        with tempfile.TemporaryDirectory() as d:
            sh(d, "git", "init", "-q")
            os.makedirs(os.path.join(d, ".harness"))
            v = os.path.join(d, ".harness", "verify")
            with open(v, "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            os.chmod(v, 0o755)
            env = clean_env(CLAUDE_PROJECT_DIR=d)
            subprocess.run([sys.executable, START], input='{"session_id":"z"}', capture_output=True, text=True, env=env)
            with open(os.path.join(d, "f.py"), "w") as f:
                f.write("x=1")
            r = subprocess.run([sys.executable, GATE], input='{"session_id":"z"}', capture_output=True, text=True, env=env)
            self.assertEqual(json.loads(r.stdout)["decision"], "block")


    def test_commit_made_by_the_agent_before_stop_is_still_verified(self):
        # the agent edits AND commits before the first gate(): the tree is clean again,
        # only HEAD moved — a tree_id that ignores HEAD would skip the check entirely
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        sh(self.root, "git", "commit", "-qam", "agent-commit")
        self.assertEqual(self.gate()["decision"], "block")

    def test_single_huge_line_output_is_char_capped(self):
        self.verify("python3 -c 'print(\"E\" * 20000)'; exit 1")
        self.start()
        self.write("a.txt", "2")
        r = self.gate()
        self.assertLess(len(r["reason"]), 4500)
        self.assertIn("[truncated]", r["reason"])

    def test_subdir_project_sees_every_edit_not_only_the_first(self):
        # without `diff --relative`, paths come out repo-rooted and lstat sees "gone" for
        # EVERY edit — both fingerprints match and the second edit is silently skipped
        self.write("sub/x.txt", "1")
        sh(self.root, "git", "add", "sub/x.txt")
        sh(self.root, "git", "commit", "-qm", "sub")
        sub = os.path.join(self.root, "sub")
        os.makedirs(os.path.join(sub, ".harness"), exist_ok=True)
        v = os.path.join(sub, ".harness", "verify")
        with open(v, "w") as f:
            f.write("#!/usr/bin/env bash\necho x >> '%s'\nexit 0\n" % self.counter)
        os.chmod(v, 0o755)
        env = clean_env(CLAUDE_PROJECT_DIR=sub)
        run = lambda s: subprocess.run([sys.executable, s], input='{"session_id":"sd"}',
                                       capture_output=True, text=True, env=env, check=True)
        run(START)
        self.write("sub/x.txt", "2")
        run(GATE)
        self.write("sub/x.txt", "3333")
        run(GATE)
        self.assertEqual(self.runs(), 2)

    def test_bad_timeout_bounds_are_clamped(self):
        self.verify("sleep 0.1; exit 0")
        self.start()
        self.write("a.txt", "2")
        self.assertIsNone(self.gate(env={"HARNESS_VERIFY_TIMEOUT": "0"}))

    def test_broken_symlink_retarget_is_seen(self):
        # os.stat on a dangling symlink raises -> fingerprint "gone" for BOTH targets;
        # os.lstat fingerprints the link itself (size = target-name length differs here)
        self.verify("exit 0")
        self.start()
        os.symlink("t.txt", os.path.join(self.root, "link"))  # target never created
        self.gate()
        self.assertEqual(self.runs(), 1)
        os.remove(os.path.join(self.root, "link"))
        os.symlink("target2.txt", os.path.join(self.root, "link"))
        self.gate()
        self.assertEqual(self.runs(), 2)

    def test_fails_map_is_pruned_to_50(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import lib
        st = {"base": {}, "fails": {"s%d" % i: 1 for i in range(60)},
              "det_fails": {"s%d" % i: 1 for i in range(60)},
              "base_verify": {"s%d" % i: "h%d" % i for i in range(60)}}
        lib.save_state(self.root, st)
        with open(os.path.join(self.root, ".harness/state/gate.json")) as f:
            saved = json.load(f)
        for key in ("fails", "det_fails", "base_verify"):  # every per-session map is capped, not just `fails`
            self.assertEqual(len(saved[key]), 50, key)
            self.assertIn("s59", saved[key], key)
            self.assertNotIn("s0", saved[key], key)

    def test_state_under_the_limit_is_never_trimmed(self):
        """The trim fires at 50, not at 5: 12 recorded sessions must survive save_state intact."""
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import lib
        st = {"base": {"s%d" % i: "tree%d" % i for i in range(12)}, "fails": {"s%d" % i: 1 for i in range(12)}}
        lib.save_state(self.root, st)
        with open(os.path.join(self.root, ".harness/state/gate.json")) as f:
            saved = json.load(f)
        self.assertEqual(len(saved["base"]), 12)
        self.assertEqual(len(saved["fails"]), 12)
        self.assertIn("s0", saved["fails"])


class GateTranscriptWindowTests(Base):
    """last_assistant_text reads a bounded tail window (128 KiB default) and only widens when the
    last turn group is cut by the window edge — a normal transcript costs ONE bounded read."""

    def _spy(self, sink):
        real_open = open

        class CountingFile:
            def __init__(self, path, mode="rb"):
                self._f = real_open(path, mode)

            def seek(self, off):
                return self._f.seek(off)

            def read(self, *a):
                d = self._f.read(*a)
                sink.append(len(d))
                return d

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return self._f.__exit__(*a)

        return CountingFile

    def test_last_turn_fits_in_one_bounded_read(self):
        group = [json.dumps({"type": "assistant", "message": {"id": "m9", "role": "assistant",
                         "content": [{"type": "text", "text": "Итог прогона %d." % i}]}}) for i in (0, 1)]
        after = [json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result",
                  "tool_use_id": "t", "content": "x" * 480}]}}) for _ in range(80)]           # ~50 KB tail noise
        before = [json.dumps({"type": "user", "message": {"role": "user", "content": "w" * 480}}) for _ in range(320)]
        p = self.write("t.jsonl", "\n".join(before + group + after) + "\n")
        sink = []
        with mock.patch.object(gate, "open", self._spy(sink)):
            txt = gate.last_assistant_text(p)
        self.assertIsNotNone(txt)
        self.assertIn("Итог прогона 1.", txt)
        self.assertLessEqual(sum(sink), gate.TAIL_BYTES)  # the turn is inside the tail: no climbing to whole-file

    def test_group_cut_by_window_edge_widens_instead_of_truncating(self):
        line1 = json.dumps({"type": "assistant", "message": {"id": "m9", "role": "assistant",
                          "content": [{"type": "text", "text": "START_MARK " + "H " * 65500}]}})
        line2 = json.dumps({"type": "assistant", "message": {"id": "m9", "role": "assistant",
                          "content": [{"type": "text", "text": "ГОТОВО"}]}})
        filler = "not json at all\n" * 40
        p = self.write("t.jsonl", filler + line1 + "\n" + line2 + "\n")
        self.assertGreater(os.path.getsize(p), gate.TAIL_BYTES)
        txt = gate.last_assistant_text(p)  # group starts at the window edge: it must widen, not take line2 only
        self.assertIsNotNone(txt)
        self.assertIn("START_MARK", txt)
        self.assertIn("ГОТОВО", txt)

    def test_tail_window_is_at_least_128kib(self):
        self.assertGreaterEqual(gate.TAIL_BYTES, 1 << 17)


class StartTests(Base):
    def test_prints_kernel_task_and_state(self):
        self.write(".harness/task.md", "# Task\nGoal: ship")
        self.verify("exit 0")
        out = self.start(source="compact")
        for needle in ("Harness kernel", "Goal: ship", "branch=", "source=compact", "verify gate: .harness/verify"):
            self.assertIn(needle, out)

    def test_missing_task_and_verify_are_reported_not_fatal(self):
        out = self.start()
        self.assertIn("OFF", out)
        self.assertNotIn("task.md ---", out)

    def test_huge_task_is_truncated_under_hook_cap(self):
        self.write(".harness/task.md", "x" * 50000)
        out = self.start()
        self.assertLess(len(out), 8000)
        self.assertIn("truncated", out)

    def test_last_gate_result_shown(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2"); self.gate()
        self.assertIn("PASS", self.start(sess="s2"))

    def test_base_tree_recorded_once_per_session(self):
        self.start()
        base1 = self.base()
        self.write("a.txt", "changed")
        self.start(source="compact")
        base2 = self.base()
        self.assertEqual(base1, base2)

    def test_garbage_stdin_still_prints(self):
        self.assertIn("Harness kernel", self.call(START, raw="nope"))

    def test_repo_without_commits_prints_real_branch_not_no_git(self):
        with tempfile.TemporaryDirectory() as d:
            sh(d, "git", "init", "-q")
            out = subprocess.run([sys.executable, START], input='{"session_id":"z"}',
                                 capture_output=True, text=True,
                                 env=clean_env(CLAUDE_PROJECT_DIR=d), check=True).stdout
            self.assertIn("branch=", out)
            self.assertNotIn("branch=no-git", out)


    def test_dirty_files_excludes_harness_dir(self):
        """.harness/ churn (task.md, state/) is our own bookkeeping: dirty_files must count 0 while
        a real source edit counts 1."""
        self.write(".harness/task.md", "# Task\nGoal: X\nStatus: В РАБОТЕ\n")
        self.assertIn("dirty_files=0", self.start())
        self.write("a.txt", "2")
        self.assertIn("dirty_files=1", self.start(sess="s2"))

    def test_gate_errors_zero_when_no_error_log(self):
        self.assertIn("gate_errors=0", self.start())

    def test_gate_errors_shows_count_and_last_error(self):
        import datetime as _dt
        ts = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")
        self.write(".harness/state/gate_errors.jsonl",
                   json.dumps({"ts": ts, "session": "s1", "error": "ValueError", "msg": "x"}) + "\n"
                   + json.dumps({"ts": ts, "session": "s1", "error": "KeyError", "msg": "y"}) + "\n")
        out = self.start()
        self.assertIn("gate_errors=2 last=KeyError", out)

    def test_gate_errors_observability_does_not_change_gate(self):
        """Fail-open diagnostics must not create a block: with an error log and a passing verify the gate still passes."""
        self.verify("exit 0")
        self.start()
        self.write(".harness/state/gate_errors.jsonl",
                   json.dumps({"ts": "2026-12-15T00:00:00+0000", "session": "s1", "error": "ValueError"}) + "\n")
        self.write("a.txt", "2")
        self.assertIsNone(self.gate())
        self.assertIn("gate_errors=1 last=ValueError", self.start(sess="s2"))

    def test_state_prints_plugin_root_and_loop_same_n(self):
        out = self.start()
        self.assertIn("plugin_root=%s" % ROOT, out)  # start.py lives in <ROOT>/scripts: the plugin dir is <ROOT>
        self.assertIn("loop_same_n=8", out)  # clean_env strips HARNESS_LOOP_SAME_N: the default must show

    def test_state_loop_same_n_follows_the_env_the_guard_uses(self):
        out = self.call(START, {"session_id": "s1"}, env={"HARNESS_LOOP_SAME_N": "3"})
        self.assertIn("loop_same_n=3", out)

    def test_digest_clause_is_the_untouched_template_one_by_default(self):
        out = self.start()
        self.assertIn("delegate noisy output (>~100 lines) to `harness-core:digest`", out)
        self.assertIn("digest rule: subagent", out)
        self.assertNotIn("<!--digest-->", out)  # the marker locates the line; it never reaches the prompt

    def test_same_model_subagent_switches_the_kernel_to_the_disk_rule(self):
        """A digest subagent on one local GPU runs the same model and pays for a second full prompt."""
        out = self.call(START, {"session_id": "s1"},
                        env={"ANTHROPIC_MODEL": "qwen3.8-local", "CLAUDE_CODE_SUBAGENT_MODEL": "qwen3.8-local"})
        self.assertIn("# Harness kernel", out)                 # the kernel is rewritten, never dropped
        self.assertIn("`mkdir -p .harness/out` first, redirect it to .harness/out/<name>.log", out)
        self.assertIn("tail -n 60", out)
        self.assertNotIn("(>~100 lines)", out)
        self.assertNotIn(">400 lines", out)  # the digest tail is gone: Agent is denied in the local config
        self.assertNotIn("<!--digest-->", out)
        self.assertIn("digest rule: local disk", out)

    def test_local_single_gpu_flag_alone_switches_the_rule(self):
        out = self.call(START, {"session_id": "s1"}, env={"HARNESS_LOCAL_SINGLE_GPU": "1"})
        self.assertIn("digest rule: local disk", out)
        self.assertNotIn("(>~100 lines)", out)

    def test_different_models_keep_the_subagent_rule(self):
        out = self.call(START, {"session_id": "s1"},
                        env={"ANTHROPIC_MODEL": "big-model", "CLAUDE_CODE_SUBAGENT_MODEL": "small-model"})
        self.assertIn("digest rule: subagent", out)
        self.assertIn("(>~100 lines)", out)

    def test_env_var_present_only_on_one_side_keeps_the_subagent_rule(self):
        out = self.call(START, {"session_id": "s1"}, env={"ANTHROPIC_MODEL": "qwen3.8-local"})
        self.assertIn("digest rule: subagent", out)

    def test_both_model_vars_unset_or_empty_keep_the_subagent_rule(self):
        """`None == None` and `"" == ""` are not evidence of one local GPU: an unset env must not
        rewrite the kernel."""
        out = self.call(START, {"session_id": "s1"},
                        env={"ANTHROPIC_MODEL": "", "CLAUDE_CODE_SUBAGENT_MODEL": ""})
        self.assertIn("digest rule: subagent", out)
        self.assertIn("(>~100 lines)", out)
        env = {k: v for k, v in clean_env(CLAUDE_PROJECT_DIR=self.root).items()
               if k not in ("ANTHROPIC_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL")}
        r = subprocess.run([sys.executable, START], input=json.dumps({"session_id": "s2"}),
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("digest rule: subagent", r.stdout)

    def test_apply_digest_rule_marker_semantics(self):
        import start
        kern = "line one\nnoisy line <!--digest-->\nline three\n"
        k, rule = start.apply_digest_rule(kern, single=True)
        self.assertEqual(k, "line one\n%s\nline three" % start.LOCAL_CLAUSE)
        self.assertIn("local disk", rule)
        k, rule = start.apply_digest_rule(kern, single=False)  # marker stripped, line text kept
        self.assertEqual(k, "line one\nnoisy line\nline three")
        self.assertEqual(rule, "subagent")

    def test_kernel_without_marker_is_reported_not_silently_ignored(self):
        import start
        kern = "# Harness kernel\nno marker anywhere\n"
        k, rule = start.apply_digest_rule(kern, single=True)
        self.assertEqual(k, kern)  # untouched: a drifted template must not corrupt the kernel
        self.assertIn("template mismatch", rule)

    def test_startup_purges_stale_guard_files_but_keeps_fresh(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        gdir = os.path.join(d.name, "claude-loop-guard")
        os.makedirs(gdir)
        old, fresh = os.path.join(gdir, "old.json"), os.path.join(gdir, "fresh.json")
        with open(old, "w") as f:
            f.write("{}")
        with open(fresh, "w") as f:
            f.write("{}")
        stale = time.time() - 8 * 86400
        os.utime(old, (stale, stale))
        self.call(START, {"session_id": "s1", "source": "startup"}, env={"TMPDIR": d.name})
        self.assertFalse(os.path.exists(old))
        self.assertTrue(os.path.exists(fresh))  # running sessions are never touched

    def test_compact_source_does_not_purge(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        gdir = os.path.join(d.name, "claude-loop-guard")
        os.makedirs(gdir)
        old = os.path.join(gdir, "old.json")
        with open(old, "w") as f:
            f.write("{}")
        stale = time.time() - 8 * 86400
        os.utime(old, (stale, stale))
        self.call(START, {"session_id": "s1", "source": "compact"}, env={"TMPDIR": d.name})
        self.assertTrue(os.path.exists(old))


GUARD = os.path.join(ROOT, "scripts", "loop_guard.py")


class LoopGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, payload, sess="s1", agent="main", raw=None):
        # cwd must be the tmp dir: project_root() falls back to os.getcwd(), and without cwd the
        # hook logs deny/stop lines into the REAL project's .harness/state/guard.jsonl (measured 15.12)
        payload = dict(payload, session_id=sess, agent_id=agent, cwd=self.tmp.name)
        stdin = raw if raw is not None else json.dumps(payload)
        env = clean_env(TMPDIR=self.tmp.name)
        r = subprocess.run([sys.executable, GUARD], input=stdin,
                           capture_output=True, text=True, env=env)
        return r.returncode, r.stderr

    def bash(self, cmd, **kw):
        return self.call({"tool_name": "Bash", "tool_input": {"command": cmd}}, **kw)

    def edit(self, path, **kw):
        return self.call({"tool_name": "Edit", "tool_input": {"file_path": path}}, **kw)

    def test_same_call_blocked_at_8_and_history_kept(self):
        for _ in range(7):
            self.assertEqual(0, self.bash("ls")[0])
        code, err = self.bash("ls")
        self.assertEqual(2, code)
        self.assertIn("Loop guard blocked", err)
        # history not clobbered by the blocked call: repeats stay blocked
        self.assertEqual(2, self.bash("ls")[0])

    def test_different_command_resets(self):
        for _ in range(7):
            self.assertEqual(0, self.bash("ls")[0])
        self.assertEqual(0, self.bash("pwd")[0])
        self.assertEqual(0, self.bash("ls")[0])

    def test_ab_cycle_blocked_at_6(self):
        for seq in "ABABA":
            self.assertEqual(0, self.bash("cmd" + seq)[0])
        code, err = self.bash("cmdB")
        self.assertEqual(2, code)
        self.assertIn("cycles of length 2", err)  # 3 cycles of the A-B pair (PERIODS 2..4)
        self.assertEqual(2, self.bash("cmdB")[0])

    def test_tdd_pattern_allowed(self):
        for i in range(1, 4):
            self.assertEqual(0, self.bash("python3 -m unittest")[0])
            self.assertEqual(0, self.edit(f"fix{i}.py")[0])

    def test_agents_isolated_per_session(self):
        for _ in range(7):
            self.assertEqual(0, self.bash("ls", agent="main")[0])
        # sub1's different history does not reset main's
        self.assertEqual(0, self.bash("ls", agent="sub1")[0])
        self.assertEqual(2, self.bash("ls", agent="main")[0])

    def test_parallel_calls_do_not_clobber_history(self):
        """D2 (16.12): load_history -> save_json is a read-modify-write with no locking; the auditor
        measured 40 parallel calls leaving 9 history entries at CAP=12 (lost updates). N=16 distinct
        allowed calls in parallel must leave exactly min(N, CAP)=12 unique hashes."""
        def fire(i):
            env = clean_env(TMPDIR=self.tmp.name)
            payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "cmd%02d" % i},
                                  "session_id": "race", "agent_id": "main", "cwd": self.tmp.name})
            r = subprocess.run([sys.executable, GUARD], input=payload,
                               capture_output=True, text=True, env=env)
            return r.returncode, r.stderr
        with ThreadPoolExecutor(max_workers=16) as ex:
            codes = list(ex.map(fire, range(16)))
        self.assertEqual([(0, "")] * 16, codes)  # distinct calls: all allowed
        with open(os.path.join(self.tmp.name, "claude-loop-guard", "race__main.json"), encoding="utf-8") as f:
            hist = json.load(f)
        self.assertEqual(12, len(set(hist)))  # CAP = max(SAME_N 8, PAIR_CYCLES*max(PERIODS) 12)

    def test_garbage_stdin_fail_open(self):
        env = clean_env(TMPDIR=self.tmp.name, LC_ALL="C")
        r = subprocess.run([sys.executable, GUARD], input="nope",
                           capture_output=True, text=True, env=env)
        self.assertEqual(0, r.returncode)


class BashCatTests(unittest.TestCase):
    """bash_cat: a bare `cat` of a big file puts the whole file into context (kernel says use Read
    with offset/limit, or `tail -n 60` of a file already redirected to disk)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        with open(os.path.join(self.root, "big.py"), "w") as f:
            f.write("x = 1\n" * 2000)                      # 12000 B > FAT_FILE
        with open(os.path.join(self.root, "small.py"), "w") as f:
            f.write("x = 1\n" * 20)                        # 120 B
        with open(os.path.join(self.root, "exact.py"), "wb") as f:
            f.write(b"a" * 4096)                           # exactly the threshold: allowed

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, cmd, sess="cat", env=None):
        payload = {"session_id": sess, "agent_id": "main", "tool_name": "Bash",
                   "tool_input": {"command": cmd}, "cwd": self.root}
        r = subprocess.run([sys.executable, GUARD], input=json.dumps(payload), capture_output=True,
                           text=True, env=clean_env(TMPDIR=self.tmp.name, **(env or {})))
        return r.returncode, r.stderr, r.stdout

    def test_bare_cat_of_big_file_blocked(self):
        code, err, out = self.call("cat big.py")
        self.assertEqual(2, code)
        self.assertIn("bash_cat", err)
        self.assertIn("12000 B", err)
        self.assertEqual("", out)

    def test_threshold_is_exclusive(self):
        self.assertEqual(0, self.call("cat exact.py")[0])
        with open(os.path.join(self.root, "over.py"), "wb") as f:
            f.write(b"a" * 4097)
        self.assertEqual(2, self.call("cat over.py")[0])

    def test_bounded_redirected_and_unparseable_forms_allowed(self):
        for cmd in ("cat small.py", "cat big.py | rg x", "cat big.py > out.txt", "tail -n 60 big.py",
                    "head -n 20 big.py", "head big.py", "cat nothere.py", "cat .",
                    "cat <<EOF\n%s\nEOF" % ("z" * 5000), "echo $(cat big.py)", "python3 -c 'print(1)'",
                    "rg pattern big.py", "cat *.py"):
            self.assertEqual(0, self.call(cmd, sess="ok-%d" % len(cmd))[0], cmd)

    def test_unbounded_head_tail_of_a_big_file_blocked(self):
        # HEAD_TAIL_MAX 150: `tail -n 60` is what the kernel prescribes, 400 lines of a 12 KB file is not
        self.assertEqual(2, self.call("tail -n 400 big.py")[0])
        self.assertEqual(2, self.call("head -n 151 big.py")[0])
        self.assertEqual(0, self.call("tail -n 150 big.py")[0])

    def test_abs_path_and_search_split_are_judged(self):
        self.assertEqual(2, self.call("cat %s/big.py" % self.root)[0])
        self.assertEqual(2, self.call("cd sub || cat big.py")[0])

    def test_three_fat_cats_stop_the_session(self):
        for i in (1, 2):
            code, err, out = self.call("cat big.py")
            self.assertEqual(2, code)
            self.assertIn("block %d/3" % i, err)
        code, err, out = self.call("cat big.py")
        self.assertEqual(0, code)
        self.assertIn('"continue": false', out)
        self.assertIn("3 consecutive blocked calls", out)

    def test_allowed_call_resets_the_counter(self):
        self.assertEqual(2, self.call("cat big.py")[0])
        self.assertEqual(0, self.call("ls")[0])
        self.assertIn("block 1/3", self.call("cat big.py")[1])

    def test_guard_off_allows_fat_cat(self):
        self.assertEqual(0, self.call("cat big.py", env={"HARNESS_GATE": "0"})[0])


class VerifyIdentityTests(Base):
    """tree_id() deliberately ignores .harness/, so the gate must also key on the verify script's own hash:
    a verify created or edited mid-session must run again, while task.md edits stay invisible."""

    def test_verify_created_mid_session_runs(self):
        self.start()                      # SessionStart with no .harness/verify yet
        startup_tree = self.base()
        self.verify("exit 0")             # only .harness/ changed: tree_id() says 'nothing changed'
        self.assertIsNone(self.gate())    # verify passed
        self.assertEqual(self.runs(), 1)  # it really ran — a cached tree match must not skip a new script
        self.assertEqual(self.base(), startup_tree)

    def test_verify_edited_mid_session_reruns(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), 1)
        self.verify("echo CHANGED; exit 1")  # the tree is byte-identical for tree_id()
        r = self.gate()
        self.assertEqual(r["decision"], "block")
        self.assertIn("CHANGED", r["reason"])
        self.assertEqual(self.runs(), 2)

    def test_task_md_only_change_is_still_ignored(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")
        self.gate()
        runs = self.runs()
        self.write(".harness/task.md", "progress")
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), runs)

    def test_verify_gave_up_records_its_own_hash(self):
        """A give-up caches the tree AND the script that failed: editing only .harness/verify must re-open it."""
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        with open(os.path.join(self.root, ".harness", "state", "gate.json")) as f:
            st = json.load(f)
        st.pop("base_verify", None)  # simulate a session that started before this key existed
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump(st, f)
        for _ in range(MAX_BLOCKS):
            self.assertEqual(self.gate()["decision"], "block")
        self.assertIn("gave up", self.gate()["systemMessage"])
        runs = self.runs()
        self.verify("echo REOPENED; exit 1")  # tree_id() unchanged
        r = self.gate()
        self.assertEqual(r["decision"], "block")
        self.assertIn("REOPENED", r["reason"])
        self.assertIn("attempt 1/%d" % MAX_BLOCKS, r["reason"])
        self.assertEqual(self.runs(), runs + 1)

    def test_base_verify_recorded_at_session_start(self):
        self.verify("exit 0")
        self.start()
        with open(os.path.join(self.root, ".harness", "state", "gate.json")) as f:
            st = json.load(f)
        self.assertIn("s1", st["base_verify"])
        self.assertEqual(st["base_verify"]["s1"], gate.file_sha1(os.path.join(self.root, ".harness", "verify")))


class CounterSplitTests(Base):
    """`fails` (verify) and `det_fails` (detectors) are separate MAX_BLOCKS budgets: cosmetic lead-in
    blocks must not switch the Oracle off for the rest of the session."""

    def state(self):
        with open(os.path.join(self.root, ".harness", "state", "gate.json")) as f:
            return json.load(f)

    def stop(self, msg=None):
        payload = {"session_id": "s1"}
        if msg is not None:
            payload["last_assistant_message"] = msg
        out = self.call(GATE, payload)
        return json.loads(out) if out.strip() else None

    def test_two_detector_blocks_leave_the_verify_budget_intact(self):
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        for i in (1, 2):
            r = self.stop("Сейчас проверю:")
            self.assertEqual(r["decision"], "block")
            self.assertIn("attempt %d/%d" % (i, MAX_BLOCKS), r["reason"])
        r = self.stop()  # a clean stop: verify runs with a fresh budget
        self.assertEqual(r["decision"], "block")
        self.assertIn("exited 1", r["reason"])
        self.assertIn("attempt 1/%d" % MAX_BLOCKS, r["reason"])
        st = self.state()
        self.assertEqual(st.get("det_fails", {}).get("s1"), 2)
        self.assertEqual(st.get("fails", {}).get("s1"), 1)
        self.assertEqual(self.runs(), 1)  # the detector blocks never ran verify

    def test_detector_gave_up_falls_through_to_verify(self):
        """Since 15.12 a detector GAVE_UP does not switch the Oracle off: verify runs on the same stop
        and, if it fails, the stop is blocked by verify's own fresh budget."""
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "2")
        for _ in range(MAX_BLOCKS):
            self.assertEqual(self.stop("Сейчас проверю:")["decision"], "block")
        r = self.stop("Сейчас проверю:")  # the 4th: detectors gave up -> verify runs and fails
        self.assertEqual(r["decision"], "block")
        self.assertIn("exited 1", r["reason"])
        self.assertIn("attempt 1/%d" % MAX_BLOCKS, r["reason"])
        self.assertEqual(self.runs(), 1)  # verify was executed on the give-up stop
        self.assertNotIn("s1", self.state().get("det_fails", {}))
        self.assertEqual(self.state().get("fails", {}).get("s1"), 1)

    def test_pass_hit_clears_stale_counters(self):
        """clear_fails path (pass_hit, no verify re-run): stale per-kind counters must be dropped."""
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")  # dirty: the first stop really runs verify and records `pass`
        self.assertIsNone(self.stop())
        st = self.state()
        st["fails"] = {"s1": 1}
        st["det_fails"] = {"s1": 2}
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump(st, f)
        runs = self.runs()
        self.assertIsNone(self.stop())  # same tree: verify skipped, counters must clear anyway
        st = self.state()
        self.assertNotIn("s1", st.get("fails", {}))
        self.assertNotIn("s1", st.get("det_fails", {}))
        self.assertEqual(self.runs(), runs)

    def test_allowed_stop_clears_both_counters(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")
        self.assertEqual(self.stop("Сейчас проверю:")["decision"], "block")
        self.assertIsNone(self.stop())
        st = self.state()
        self.assertNotIn("s1", st.get("det_fails", {}))
        self.assertNotIn("s1", st.get("fails", {}))


class GaveUpSingleJsonTests(Base):
    """After a detector GAVE_UP the gate prints exactly one JSON object per stop; since 15.12 the stop
    still goes through guard 3, and the give-up notice is merged into the single systemMessage."""

    def test_gave_up_prints_one_json_and_no_res_field(self):
        os.makedirs(os.path.join(self.root, ".harness", "state"))
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump({"det_fails": {"s1": 3}}, f)  # the detector's own counter, not verify's
        p = self.write(".harness/verify", "#!/usr/bin/env bash\nexit 1\n")  # not executable: used to add a 2nd JSON
        os.chmod(p, 0o644)
        out = self.call(GATE, {"session_id": "s1", "last_assistant_message": "Сейчас проверю:"})
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, out)
        msg = json.loads(lines[0])["systemMessage"]
        self.assertIn("gave up", msg)
        self.assertEqual(msg.count("gave up"), 1, "the give-up notice must not be duplicated")
        with open(os.path.join(self.root, ".harness", "state", "gate.jsonl")) as f:
            rec = json.loads(f.read().splitlines()[-1])
        self.assertEqual(rec["result"], "GAVE_UP")
        self.assertNotIn("res", rec)
        self.assertIs(rec["verify_exists"], True)  # a verify script exists; a detector GAVE_UP never runs it

    def state(self):
        with open(os.path.join(self.root, ".harness", "state", "gate.json")) as f:
            return json.load(f)

    def test_detector_gave_up_verify_pass_is_one_merged_json(self):
        """Detector GAVE_UP + verify PASS on the same stop: one systemMessage, both results in gate.jsonl."""
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump({"det_fails": {"s1": MAX_BLOCKS}}, f)
        out = self.call(GATE, {"session_id": "s1", "last_assistant_message": "Сейчас проверю:"})
        lines = [ln for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, out)
        msg = json.loads(lines[0])["systemMessage"]
        self.assertIn("gave up", msg)
        self.assertEqual(msg.count("gave up"), 1, "the give-up notice must not be duplicated")
        self.assertIn("verify PASS", msg)
        with open(os.path.join(self.root, ".harness", "state", "gate.jsonl")) as f:
            recs = [json.loads(ln) for ln in f.read().splitlines()]
        self.assertEqual([r["result"] for r in recs[-2:]], ["GAVE_UP", "PASS"])

    def test_detector_gave_up_leaves_base_untouched(self):
        """A detector give-up must not record the `base` tree: guard 3 skips verify when tree == base[sess],
        so writing it there would mark an unchecked tree as settled for the rest of the session."""
        self.verify("exit 1")
        self.start()                     # SessionStart records base[s1] = the tree at startup
        startup_tree = self.base()
        self.write("a.txt", "dirty")     # a new tree; verify has never run on it
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump({"base": {"s1": startup_tree}, "det_fails": {"s1": MAX_BLOCKS}}, f)
        out = json.loads(self.call(GATE, {"session_id": "s1", "last_assistant_message": "Сейчас проверю:"}))
        # the detector gave up, but verify ran on the same stop and blocked it (fresh verify budget)
        self.assertEqual(out["decision"], "block")
        self.assertIn("attempt 1/%d" % MAX_BLOCKS, out["reason"])
        self.assertEqual(self.base(), startup_tree)  # a detector give-up still must not record base
        # the next clean stop must still run verify on that unverified tree
        r = json.loads(self.call(GATE, {"session_id": "s1"}))
        self.assertEqual(r["decision"], "block")
        self.assertIn("exited 1", r["reason"])
        self.assertIn("attempt 2/%d" % MAX_BLOCKS, r["reason"])

    def test_verify_gave_up_records_base(self):
        """The give-up that DOES record base: after 3 failing verify runs the same tree is not re-run."""
        self.verify("exit 1")
        self.start()
        self.write("a.txt", "dirty")
        with open(os.path.join(self.root, ".harness", "state", "gate.json"), "w") as f:
            json.dump({"fails": {"s1": MAX_BLOCKS}}, f)
        out = self.call(GATE, {"session_id": "s1"})
        self.assertIn("gave up", json.loads(out)["systemMessage"])
        given_up_tree = self.base()
        self.assertNotEqual(given_up_tree, "nogit")
        runs = self.runs()
        self.assertEqual(self.call(GATE, {"session_id": "s1"}).strip(), "")  # same tree: verify skipped
        self.assertEqual(self.runs(), runs)  # verify was not run again


class DetectorTests(Base):
    """Lead-in/empty-turn and task-completion detectors: run on ANY tree, even without .harness/verify."""

    def transcript(self, blocks, mid="m1"):
        lines = [json.dumps({"type": "assistant", "uuid": "u%d" % i,
                             "message": {"role": "assistant", "id": mid, "content": [b]}})
                 for i, b in enumerate(blocks)]
        return self.write("transcript.jsonl", "\n".join(lines) + "\n")

    def det(self, blocks, sess="s1", mid="m1", path=None):
        p = path or self.transcript(blocks, mid)
        out = self.call(GATE, {"session_id": sess, "transcript_path": p})
        return json.loads(out) if out.strip() else None


class DetectorLeadInTests(DetectorTests):
    def test_leadin_colon_blocks_on_clean_tree_without_verify(self):
        r = self.det([{"type": "text", "text": "Проверил бинарь, вот что он показал:"}])
        self.assertEqual(r["decision"], "block")
        self.assertIn("truncated_leadin", r["reason"])

    def test_ellipsis_leadin_blocks(self):
        self.assertIn("truncated_leadin", self.det([{"type": "text", "text": "Дальше будет интересно…"}])["reason"])

    def test_short_promise_without_ellipsis_blocks(self):
        self.assertIn("truncated_leadin", self.det([{"type": "text", "text": "Сейчас проверю"}])["reason"])

    def test_complete_reply_passes(self):
        self.assertIsNone(self.det([{"type": "text",
                                     "text": "Готово: медиана 130.1 t/s. Отчёт в .harness/out/ab173/results.tsv."}]))

    def test_table_and_codeblock_endings_pass(self):
        t = "| метрика | значение |\n|---|---|\n| engine | 130.1 |"
        self.assertIsNone(self.det([{"type": "text", "text": t}]))
        c = "Вот патч:\n```bash\ncp a b\n```"
        self.assertIsNone(self.det([{"type": "text", "text": c}]))

    def test_long_complete_reply_starting_with_let_me_passes(self):
        self.assertIsNone(self.det([{"type": "text", "text": "Let me check the logs. " + "x" * 300}]))

    def test_thinking_blocks_excluded_turn_grouped_by_id(self):
        blocks = [{"type": "thinking", "thinking": "надо доделать"}, {"type": "text", "text": "Итог готов."}]
        self.assertIsNone(self.det(blocks))  # full text with thinking around it passes

    def test_multi_text_blocks_same_turn_concatenated(self):
        p = self.transcript([{"type": "text", "text": "Проверка завершена. Результат ниже:"}], mid="m0")
        with open(p, "a", encoding="utf-8") as f:  # same message.id, another text block
            f.write(json.dumps({"type": "assistant", "uuid": "u9",
                                "message": {"role": "assistant", "id": "m0",
                                           "content": [{"type": "text", "text": "\nПрофиль: ok"}]}}) + "\n")
        out = self.call(GATE, {"session_id": "s1", "transcript_path": p})
        self.assertIsNone(json.loads(out) if out.strip() else None)

    def test_earlier_turn_not_used_when_final_turn_is_short_promise(self):
        p = self.transcript([{"type": "text", "text": "Отчёт полный, серия закрыта и проверена гейтом."}], mid="m0")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps({"type": "assistant", "uuid": "u9",
                                "message": {"role": "assistant", "id": "m1",
                                           "content": [{"type": "text", "text": "сейчас проверю"}]}}) + "\n")
        r = json.loads(self.call(GATE, {"session_id": "s1", "transcript_path": p}))
        self.assertEqual(r["decision"], "block")

    def test_empty_visible_turn_blocks(self):
        r = self.det([{"type": "thinking", "thinking": "осталось только отчитаться"}])
        self.assertEqual(r["decision"], "block")
        self.assertIn("empty_turn", r["reason"])

    def test_tool_use_turn_fails_open(self):
        self.assertIsNone(self.det([{"type": "text", "text": "Проверю:"},
                                    {"type": "tool_use", "name": "Bash", "id": "t1", "input": {}}]))

    def test_broken_transcript_fails_open(self):
        p = self.write("transcript.jsonl", "}{not json\n\n")
        self.assertIsNone(self.det([], path=p))

    def test_missing_transcript_fails_open(self):
        self.assertIsNone(self.det([], path=os.path.join(self.root, "nope.jsonl")))

    def test_shared_cap_three_blocks_then_release(self):
        for _ in range(3):
            self.assertEqual("block", self.det([{"type": "text", "text": "вот что показали замеры:"}])["decision"])
        r = self.det([{"type": "text", "text": "вот что показали замеры:"}])
        self.assertNotEqual("block", (r or {}).get("decision"))
        self.assertIn("gave up", r["systemMessage"])
        self.assertEqual(r["systemMessage"].count("gave up"), 1, "the give-up notice must not be duplicated")

    def test_detector_block_logged_with_reason(self):
        self.det([{"type": "text", "text": "сейчас запущу тесты:"}])
        with open(os.path.join(self.root, ".harness/state/gate.jsonl"), encoding="utf-8") as f:
            lines = f.read().splitlines()
        rec = json.loads(lines[-1])
        self.assertEqual(rec["result"], "BLOCK")
        self.assertIn("truncated_leadin", rec["reasons"])

    def test_no_false_positive_now_it_works(self):
        self.assertIsNone(self.det([{"type": "text", "text": "Сейчас всё работает. 65 тестов OK."}]))

    def test_question_passes(self):
        self.assertIsNone(self.det([{"type": "text", "text": "Запустить тесты?"}]))
        self.assertIsNone(self.det([{"type": "text", "text": "Now I'll check the output?"}]))

    def test_sidechain_turns_skipped(self):
        p = self.write("transcript.jsonl", json.dumps(
            {"type": "assistant", "isSidechain": True,
             "message": {"id": "m1", "role": "assistant", "content": [{"type": "text", "text": "проверяю:"}]}}) + "\n")
        self.assertIsNone(self.det([], path=p))

    def test_allowed_stop_resets_streak(self):
        bad = self.write("bad.jsonl", json.dumps(
            {"type": "assistant", "message": {"id": "m1", "role": "assistant",
             "content": [{"type": "text", "text": "Проверяю:"}]}}) + "\n")
        good = self.write("good.jsonl", json.dumps(
            {"type": "assistant", "message": {"id": "m2", "role": "assistant",
             "content": [{"type": "text", "text": "Готово: ok."}]}}) + "\n")
        p = os.path.join(self.root, "t.jsonl")
        for path, expect in ((bad, "block"), (good, None), (bad, "block")):
            shutil.copy(path, p)
            out = self.call(GATE, {"session_id": "s1", "transcript_path": p})
            r = json.loads(out) if out.strip() else None
            if expect:
                self.assertEqual(r["decision"], expect)
                self.assertIn("attempt 1/3", r["reason"])
            else:
                self.assertIsNone(r)


class DetectorTaskTests(DetectorTests):
    def gate_t(self):
        return self.gate()

    def test_status_negative_substring_blocks(self):
        self.write(".harness/task.md", "# Task\nGoal: X\nStatus: НЕ ВЫПОЛНЕНО\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_status_in_progress_blocks(self):
        self.write(".harness/task.md", "Status: В РАБОТЕ\n")
        self.assertIn("task_incomplete", self.gate_t()["reason"])

    def test_status_done_passes(self):
        self.write(".harness/task.md", "Status: ВЫПОЛНЕНО. Прод стабилен.\n")
        self.assertIsNone(self.gate_t())

    def test_status_done_english_passes(self):
        self.write(".harness/task.md", "Status: DONE\n")
        self.assertIsNone(self.gate_t())

    def test_status_awaiting_operator_passes(self):
        """Waiting short-circuits the open-box check too: an ОЖИДАНИЕ task with unfinished boxes
        must pass (otherwise the kernel's 'waiting' rule would contradict the gate)."""
        self.write(".harness/task.md", "Status: ОЖИДАНИЕ ОПЕРАТОРА — нужен пуск стенда.\n"
                                       "- [ ] ждём ответа\n")
        self.assertIsNone(self.gate_t())

    def test_hash_status_section_done_passes(self):
        self.write(".harness/task.md", "# Task\nGoal: X\n## Status\n- Phase: DONE\n")
        self.assertIsNone(self.gate_t())

    def test_hash_status_section_without_label_blocks(self):
        """No `Status:`/`Phase:` line: the `#{1,4} Status` fallback must still read the first
        non-empty line under the header (`- В РАБОТЕ` -> block)."""
        self.write(".harness/task.md", "# Task\nGoal: X\n## Status\n- В РАБОТЕ\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_hash_status_section_h4_active_blocks(self):
        self.write(".harness/task.md", "# Task\nGoal: X\n#### status\nВ РАБОТЕ\n")
        self.assertIn("task_incomplete", self.gate_t()["reason"])

    def test_template_fresh_clean_tree_passes(self):
        with open(os.path.join(ROOT, "templates", "task.md"), encoding="utf-8") as f:
            tpl = f.read()
        self.write(".harness/task.md", tpl)
        self.assertIsNone(self.gate_t())

    def test_dirty_tree_with_open_boxes_blocks(self):
        self.write(".harness/task.md", "Goal: X\nAcceptance:\n- [ ] доделать шаг 2\n")
        self.write("a.txt", "2")  # dirty
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_checked_boxes_pass(self):
        self.write(".harness/task.md", "Goal: X\n- [x] шаг 1\n- [x] шаг 2\n")
        self.write("a.txt", "2")
        self.assertIsNone(self.gate_t())

    def test_custom_status_open_box_with_template_legend_blocks(self):
        """The template's `# legend: not started | ...` line must not mask open boxes under a custom Status."""
        with open(os.path.join(ROOT, "templates", "task.md"), encoding="utf-8") as f:
            tpl = f.read()
        self.write(".harness/task.md", tpl.replace("Status: not started", "Status: working on parser"))
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_no_task_md_is_noop(self):
        self.write("a.txt", "2")
        self.assertIsNone(self.gate_t())

    def test_detector_runs_even_when_verify_passes(self):
        self.verify("exit 0")
        self.start()
        self.write(".harness/task.md", "Status: В РАБОТЕ\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    # --- D3 (16.12): status/checkbox consistency. Tests first; each one reproduces a hole. ---

    def test_active_beats_waiting_status_blocks(self):
        """"В РАБОТЕ, ждём оператора": WAIT_RE used to match first and pass. Active status must block."""
        self.write(".harness/task.md", "Status: В РАБОТЕ, ждём оператора\n- [ ] недделано\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_partial_done_with_open_boxes_blocks(self):
        """DONE_RE.search matched 'done' inside 'partially done' and skipped the box check."""
        self.write(".harness/task.md", "Status: partially done\n- [ ] rest\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_vypolneno_chastialno_with_open_boxes_blocks(self):
        self.write(".harness/task.md", "Status: ВЫПОЛНЕНО частично\n- [ ] остаток\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_done_with_open_boxes_blocks(self):
        """Strict rule (operator 16.12): `Status: ВЫПОЛНЕНО` with unchecked acceptance boxes is not done."""
        self.write(".harness/task.md", "Status: ВЫПОЛНЕНО\nAcceptance:\n- [ ] критерий 2\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_finished_with_open_boxes_blocks(self):
        """`finished` is not in DONE_RE: it must not pass with open boxes (BOX_RE path)."""
        self.write(".harness/task.md", "Status: finished\n- [ ] rest\n")
        r = self.gate_t()
        self.assertEqual(r["decision"], "block")
        self.assertIn("task_incomplete", r["reason"])

    def test_done_with_all_boxes_checked_passes(self):
        self.write(".harness/task.md", "Status: ВЫПОЛНЕНО\n- [x] критерий 1\n- [x] критерий 2\n")
        self.assertIsNone(self.gate_t())


class PayloadLogTests(Base):
    """B1: every gate invocation appends one diagnostic line to .harness/state/stop_payload.jsonl."""

    def raw_payload(self, sess="pl1"):
        return json.dumps({"hook_event_name": "Stop", "session_id": sess, "transcript_path": "/nope.jsonl",
                           "last_assistant_message": "abc"})

    def test_invocation_logged_and_stdout_unchanged(self):
        self.assertIsNone(self.gate(sess="pl1", raw=self.raw_payload()))  # fail-open path: silence
        p = os.path.join(self.root, ".harness/state/stop_payload.jsonl")
        self.assertTrue(os.path.isfile(p))
        with open(p, encoding="utf-8") as f:
            d = json.loads(f.readlines()[-1])
        self.assertEqual(d["session_id"], "pl1")
        self.assertEqual(d["hook_event_name"], "Stop")
        self.assertEqual(d["keys"], sorted(d["keys"]))
        self.assertIn("transcript_path", d["keys"])
        self.assertTrue(d["has_last_assistant_message"])
        self.assertEqual(d["last_assistant_message_len"], 3)
        self.assertTrue(d["ts"])

    def test_second_invocation_appends(self):
        for _ in range(2):
            self.gate(sess="pl2", raw=self.raw_payload("pl2"))
        p = os.path.join(self.root, ".harness/state/stop_payload.jsonl")
        with open(p, encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 2)


class DetectorErrorTests(Base):
    """D1: an exception inside the detector block is logged to .harness/state/gate_errors.jsonl, not swallowed."""

    def test_raising_detector_is_logged_and_fail_open(self):
        wrap = self.write("wrap.py", (
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import gate\n"
            "def boom(path):\n"
            "    raise RuntimeError('synthetic boom')\n"
            "gate.last_assistant_text = boom\n"
            "gate.main()\n" % os.path.join(ROOT, "scripts")))
        out = self.call(wrap, {"session_id": "er1"})
        self.assertEqual(out, "")  # gate stays silent: fail open
        p = os.path.join(self.root, ".harness/state/gate_errors.jsonl")
        self.assertTrue(os.path.isfile(p))
        with open(p, encoding="utf-8") as f:
            d = json.loads(f.readline())
        self.assertEqual(d["session"], "er1")
        self.assertEqual(d["error"], "RuntimeError")
        self.assertIn("synthetic boom", d["msg"])
        self.assertTrue(d["ts"])


_sentinel_none = object()


class PayloadTextSourceTests(DetectorTests):
    """E1: lead-in text comes from payload.last_assistant_message when it is a string; transcript otherwise."""

    def detp(self, sess="ps1", msg=_sentinel_none, tr_blocks=None):
        tpath = self.transcript(tr_blocks) if tr_blocks is not None else "/nope.jsonl"
        payload = {"session_id": sess, "transcript_path": tpath, "hook_event_name": "Stop"}
        if msg is not _sentinel_none:
            payload["last_assistant_message"] = msg
        out = self.call(GATE, payload)
        return json.loads(out) if out.strip() else None

    def test_payload_message_wins_over_stale_transcript(self):
        stale = self.transcript([{"type": "text", "text": "работаю"},
                                 {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}])
        out = self.call(GATE, {"session_id": "psa", "transcript_path": stale,
                               "last_assistant_message": "Так, смотрим вывод:"})
        r = json.loads(out)
        self.assertEqual(r["decision"], "block")
        self.assertIn("truncated_leadin", r["reason"])

    def test_complete_payload_message_silent(self):
        self.assertIsNone(self.detp(msg="Готово: ok."))

    def test_no_key_falls_back_to_transcript(self):
        r = self.detp(tr_blocks=[{"type": "text", "text": "Проверяю:"}])
        self.assertEqual(r["decision"], "block")
        self.assertIn("truncated_leadin", r["reason"])

    def test_empty_payload_message_is_empty_turn(self):
        r = self.detp(msg="")
        self.assertEqual(r["decision"], "block")
        self.assertIn("empty_turn", r["reason"])

    def test_nonstring_payload_message_falls_back(self):
        r = self.detp(msg=42, tr_blocks=[{"type": "text", "text": "Проверяю:"}])
        self.assertEqual(r["decision"], "block")
        self.assertIn("truncated_leadin", r["reason"])

    def test_diag_fields_present(self):
        self.detp(msg="Проверил. Итог такой.")
        p = os.path.join(self.root, ".harness/state/stop_payload.jsonl")
        with open(p, encoding="utf-8") as f:
            d = json.loads(f.readlines()[-1])
        for k in ("src", "seen_len", "seen_tail", "transcript_tail", "decision"):
            self.assertIn(k, d)
        self.assertEqual(d["src"], "payload")
        self.assertEqual(d["seen_tail"], "Проверил. Итог такой.")
        self.assertIsNone(d["decision"])


class StopDiagTests(unittest.TestCase):
    """stopdiag.py: read-only classifier of a stop, one synthetic state dir per class."""

    STOPDIAG = os.path.join(ROOT, "scripts", "stopdiag.py")

    def run_diag(self, root, extra=(), env=None):
        r = subprocess.run([sys.executable, self.STOPDIAG, "--project", root] + list(extra),
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def makedir(self, files):
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, ".harness/state"))
        for rel, body in files.items():
            p = os.path.join(d, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w", encoding="utf-8") as f:
                f.write(body)
        self.addCleanup(shutil.rmtree, d, True)
        return d

    def iso(self):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def iso_off(self, secs):
        return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(time.time() + secs))

    def payload_line(self, **kw):
        rec = {"ts": self.iso(), "session_id": "s1", "hook_event_name": "Stop", "src": "payload"}
        rec.update(kw)
        return json.dumps(rec) + "\n"

    def test_F_detector_crashed(self):
        d = self.makedir({".harness/state/gate_errors.jsonl":
                          json.dumps({"ts": self.iso(), "session": "s1", "error": "RuntimeError", "msg": "boom"}) + "\n"})
        self.assertIn("CLASS: F", self.run_diag(d))

    def test_A_api_error(self):
        d = self.makedir({".harness/state/stopfailure.jsonl":
                          json.dumps({"ts": self.iso(), "payload": {"hook_event_name": "StopFailure",
                                                                    "error": "rate_limit", "error_details": "qps"}}) + "\n"})
        out = self.run_diag(d)
        self.assertIn("CLASS: A", out)
        self.assertIn("rate_limit", out)

    def test_C_detector_miss(self):
        d = self.makedir({".harness/state/stop_payload.jsonl":
                          self.payload_line(decision=None, seen_tail="Сейчас проверю:",
                                            last_assistant_message_len=15)})
        self.assertIn("CLASS: C", self.run_diag(d))

    def test_B_blocked(self):
        d = self.makedir({".harness/state/stop_payload.jsonl":
                          self.payload_line(decision="detector:truncated_leadin", seen_tail="Проверка:")})
        self.assertIn("CLASS: B", self.run_diag(d))

    def test_B_gave_up(self):
        d = self.makedir({
            ".harness/state/stop_payload.jsonl": self.payload_line(decision="detector:empty_turn", seen_tail=""),
            ".harness/state/gate.jsonl": json.dumps({"session": "s1", "result": "GAVE_UP", "attempt": 4,
                                                     "ts": time.time()}) + "\n"})
        self.assertIn("gave_up_after_3_blocks", self.run_diag(d))

    def test_D_normal_stop(self):
        d = self.makedir({".harness/state/stop_payload.jsonl":
                          self.payload_line(decision=None, seen_tail="Готово: 75 тестов OK.",
                                            last_assistant_message_len=25),
                          ".harness/task.md": "Goal: X\nStatus: ВЫПОЛНЕНО\n"})
        out = self.run_diag(d)
        self.assertIn("CLASS: D", out)
        self.assertIn("ВЫПОЛНЕНО", out)

    def test_E_empty_dir(self):
        d = self.makedir({})
        out = self.run_diag(d)
        self.assertIn("CLASS: E", out)

    def test_E_garbage_json(self):
        d = self.makedir({".harness/state/stop_payload.jsonl": "not json {{{\n",
                          ".harness/state/gate.jsonl": "also not json\n"})
        self.assertIn("CLASS: E", self.run_diag(d))


class StopDiagEventTests(StopDiagTests):
    """Per-event classification: each log record is one event; CLASS = event nearest --around."""

    def iso_at(self, hhmm):
        return time.strftime("%Y-%m-%d", time.localtime()) + "T" + hhmm + ":00" + time.strftime("%z")

    def test_two_events_around_picks_class(self):
        d = self.makedir({
            ".harness/state/stop_payload.jsonl":
                self.payload_line(ts=self.iso_at("12:16"), decision="detector:truncated_leadin",
                                  seen_tail="Сейчас запущу тесты:", last_assistant_message_len=24)
                + self.payload_line(ts=self.iso_at("12:21"), decision=None, seen_tail="Готово: 91 тест OK.",
                                    last_assistant_message_len=22),
            ".harness/state/gate.jsonl":
                json.dumps({"session": "s1", "result": "BLOCK", "reason": "truncated_leadin",
                            "attempt": 1, "ts": self.iso_at("12:16")}) + "\n"})
        out21 = self.run_diag(d, ["--around", "12:21", "--window", "15"])
        self.assertIn("CLASS: D", out21)
        out16 = self.run_diag(d, ["--around", "12:16", "--window", "15"])
        self.assertIn("CLASS: B", out16)
        for out in (out16, out21):
            self.assertIn("Сейчас запущу тесты:", out)
            self.assertIn("Готово: 91 тест OK.", out)

    def test_no_around_freshest_event(self):
        d = self.makedir({".harness/state/stop_payload.jsonl":
                          self.payload_line(ts=self.iso_off(-600), decision="detector:truncated_leadin",
                                            seen_tail="Подводка:")
                          + self.payload_line(ts=self.iso_off(-60), decision=None, seen_tail="Финиш.",
                                              last_assistant_message_len=7)})
        self.assertIn("CLASS: D", self.run_diag(d))

    def test_untruncated_chosen_event(self):
        long_tail = "Х" * 300
        d = self.makedir({".harness/state/stopfailure.jsonl":
                          json.dumps({"ts": self.iso_at("12:16"), "payload": {"hook_event_name": "StopFailure",
                                                                             "error": "overloaded",
                                                                             "error_details": long_tail}}) + "\n"})
        out = self.run_diag(d, ["--around", "12:16", "--window", "15"])
        self.assertIn("CLASS: A", out)
        self.assertIn(long_tail, out)


class StopDiagTranscriptDetailTests(StopDiagTests):
    """Nearest transcript record (and assistant records sharing its message.id) get one detail line:
    stop_reason, output_tokens, content kinds, text length, last 80 chars, file line number."""

    def test_detail_line_on_synthetic_transcript(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        tdir = os.path.join(home, ".claude", "projects", "proj")
        os.makedirs(tdir)
        ev = self.iso_off(-120)
        # transcript ts is UTC: same instant as the local event ts
        tstamp = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 120))
        with open(os.path.join(tdir, "s1.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "user",
                                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                                           time.gmtime(time.time() - 122)),
                                "message": {"role": "user", "content": "go"}}) + "\n")
            f.write(json.dumps({"type": "assistant", "timestamp": tstamp,
                                "message": {"id": "m1", "role": "assistant", "stop_reason": "end_turn",
                                            "usage": {"output_tokens": 159},
                                            "content": [{"type": "thinking", "thinking": "думаю"},
                                                        {"type": "text", "text": "Проверка три:"}]}}) + "\n")
            f.write(json.dumps({"type": "assistant", "timestamp": tstamp,
                                "message": {"id": "m1", "role": "assistant",
                                            "content": [{"type": "tool_use", "name": "Bash"}]}}) + "\n")
        d = self.makedir({".harness/state/stop_payload.jsonl":
                          self.payload_line(ts=ev, session_id="s1", decision=None,
                                            seen_tail="Готово.", last_assistant_message_len=7)})
        env = clean_env()
        env["HOME"] = home
        out = self.run_diag(d, env=env)
        self.assertIn("stop_reason=end_turn out_tok=159", out)
        self.assertIn("['thinking', 'text']", out)
        self.assertIn("text_len=13", out)
        self.assertIn("'Проверка три:'", out)
        self.assertIn("line=2", out)


class RotationTests(Base):
    """Step 2: payload/failure logs over 1 MiB keep their last 2000 lines (temp file + rename)."""

    def test_stop_payload_rotates(self):
        p = os.path.join(self.root, ".harness/state/stop_payload.jsonl")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            for i in range(3000):
                f.write(json.dumps({"filler": "x" * 400, "i": i}) + "\n")
        self.assertGreater(os.path.getsize(p), 1 << 20)
        self.gate(sess="rot1", raw=json.dumps({"session_id": "rot1", "hook_event_name": "Stop"}))
        with open(p, encoding="utf-8") as f:
            lines = f.readlines()
        self.assertEqual(len(lines), 2000)
        self.assertEqual(json.loads(lines[-1])["session_id"], "rot1")

class TreeIdFingerprintTests(Base):
    """tree_id() must notice a content change when both size and mtime_ns are preserved (cp -p,
    archive extraction, os.utime(ns=)): a cached PASS must never cover an edited tree."""

    def _same_size_same_mtime_edit(self, rel, new_text):
        path = os.path.join(self.root, rel)
        old = os.stat(path)
        assert len(new_text.encode()) == old.st_size  # a same-size edit is the hole's trigger
        with open(path, "w", encoding="utf-8") as f:
            f.write(new_text)
        os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
        after = os.stat(path)
        assert after.st_size == old.st_size and after.st_mtime_ns == old.st_mtime_ns

    def test_tree_id_changes_on_content_at_identical_size_and_mtime(self):
        from lib import tree_id
        t1 = tree_id(self.root)
        self._same_size_same_mtime_edit("a.txt", "2")
        self.assertNotEqual(tree_id(self.root), t1)

    def test_gate_reruns_verify_after_such_edit(self):
        self.verify("exit 0")
        self.start()
        self.write("a.txt", "2")  # normal edit: gate runs verify once and caches the tree
        self.assertIsNone(self.gate())
        self.assertEqual(self.runs(), 1)
        self._same_size_same_mtime_edit("a.txt", "3")  # bytes changed, size+mtime_ns restored
        self.assertIsNone(self.gate())  # the old PASS must not be reusable
        self.assertEqual(self.runs(), 2)

if __name__ == "__main__":
    unittest.main()
