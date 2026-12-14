#!/usr/bin/env python3
"""Unit tests for the minimal harness patch (Qwen3.8-Flash-Next tuning, branch qwen38fn-tune):
gate.py leak detector, loop_guard.py deny/HARNESS_GATE/agent isolation, precompact.py plain stdout.
bad_call.py cases live further down; all hooks must fail open (exit 0)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)

import bad_call as gate_bad  # noqa: E402
import gate  # noqa: E402


def run_hook(script, payload, env=None, cwd=None):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)],
                       input=json.dumps(payload), capture_output=True, text=True,
                       cwd=cwd, env={**os.environ, **(env or {})})
    return p


class LeakReasonTest(unittest.TestCase):
    def test_inline_leaks(self):
        self.assertEqual(gate.leak_reason("<tool_call><function=read_file>"), "layout_leak")
        self.assertEqual(gate.leak_reason("<tool_call></tool_call>"), "layout_leak")
        self.assertEqual(gate.leak_reason("<function= Read>"), "layout_leak")
        self.assertEqual(gate.leak_reason('<invoke name="calc">'), "layout_leak")
        self.assertEqual(gate.leak_reason("<invoke\nname=\"calc\">"), "layout_leak")
        self.assertEqual(gate.leak_reason("abc\n</tool_call>"), "layout_leak")  # ^[ \t]* alt
        self.assertEqual(gate.leak_reason("<parameter=cmd>ls</parameter>"), "layout_leak")
        self.assertEqual(gate.leak_reason("<parameter name=\"cmd\">ls"), "layout_leak")
        self.assertEqual(gate.leak_reason("<tool_call>\n{\"file_path\": \"x\"}"), "layout_leak")

    def test_fenced_only_is_leak(self):
        # only pseudo-tool text inside fences, no prose at all -> the turn produced nothing real
        self.assertEqual(gate.leak_reason("```text\n<tool_call><function=Read>\n```"), "layout_leak")

    def test_fenced_with_prose_ok(self):
        # discussing leaked markup inside a code sample, with real prose around -> fine
        text = "Разобрал вывод:\n```\n<tool_call><function=Read>\n```\nВывод: движок вернул тег."
        self.assertIsNone(gate.leak_reason(text))

    def test_prose_mention_ok(self):
        # mid-sentence mention of <tool_call> (no backticks) must NOT be blocked
        self.assertIsNone(gate.leak_reason("Модель иногда печатает <tool_call> тегами вместо вызова."))
        self.assertIsNone(gate.leak_reason("См. абзац про alternative markup в отчёте."))
        # 14.12 fix: `</?function_calls>` is anchored (line start) or needs a following <invoke, so
        # Russian prose merely mentioning the tag is no longer blocked (the old "accepted caveat").
        self.assertIsNone(gate.leak_reason("Проблема была в </function_calls> разметке."))
        self.assertEqual(gate.leak_reason("Проблема была здесь\n</function_calls> вот тут"), "layout_leak")
        self.assertEqual(gate.leak_reason("<function_calls><invoke name=\"read_file\">"), "layout_leak")
        self.assertIsNone(gate.leak_reason(None))
        self.assertIsNone(gate.leak_reason(""))

    def test_function_tag_prose_ok(self):
        # 14.12: `<function=...>` is anchored (line start) or needs a following <parameter / </function>,
        # so prose mentioning `<function=Read>` without backticks is not blocked.
        self.assertIsNone(gate.leak_reason("В прозе упомянут тег <function=Read> без бэктиков."))
        self.assertEqual(gate.leak_reason("тут\n<function=Read> дальше"), "layout_leak")          # line start
        self.assertEqual(gate.leak_reason("<function=Read><parameter=path>"), "layout_leak")      # followed by <parameter
        self.assertEqual(gate.leak_reason("<function=Read></function>"), "layout_leak")           # followed by </function>

    def test_invoke_parameter_arrow_prose_ok(self):
        # 14.12 audit P2: `<=x>`, `<invoke ...name=` and `<parameter...>` are anchored the same way as
        # <function=...> — prose mentioning them without backticks is not blocked. Not [^>]*>\s*\S:
        # that would match «<parameter=cmd> без».
        self.assertIsNone(gate.leak_reason("В прозе упомянут <parameter=cmd> без бэктиков."))
        self.assertIsNone(gate.leak_reason('В прозе упомянут <invoke name="Read"> без бэктиков.'))
        self.assertIsNone(gate.leak_reason("В прозе упомянут <=Read> без бэктиков."))
        # real leaks: line start
        self.assertEqual(gate.leak_reason("тут\n<parameter=cmd>ls"), "layout_leak")
        self.assertEqual(gate.leak_reason('тут\n<invoke name="Read">'), "layout_leak")
        self.assertEqual(gate.leak_reason("тут\n<=Read>"), "layout_leak")
        # real leaks: closing context on the same line
        self.assertEqual(gate.leak_reason("текст <parameter=cmd>ls</parameter> дальше"), "layout_leak")
        self.assertEqual(gate.leak_reason('текст <invoke name="Read">f</invoke> дальше'), "layout_leak")
        self.assertEqual(gate.leak_reason("текст <=Read><=path> дальше"), "layout_leak")


class LeadinBgTest(unittest.TestCase):
    """T4 rep3 (14.12): async subagent still running, reply closes with a future promise."""

    def test_bg_promise_blocked(self):
        text = "Субагент запущен и читает лог noisy.log, вердикт одной строкой пришлю сразу по его завершении."
        self.assertIsNone(gate.leadin_reason(text))  # without background tasks: a normal report
        self.assertEqual(gate.leadin_reason(text, bg_open=True), "truncated_leadin")

    def test_bg_done_report_ok(self):
        text = "Субагент завершил анализ. Вердикт: ROUTE, 130 предупреждений. Задача ВЫПОЛНЕНО."
        self.assertIsNone(gate.leadin_reason(text, bg_open=True))

    def test_promise_verbs_in_promise_re(self):
        for verb in ("Пришлю результат позже.", "Сообщу сразу после теста.", "Вышлю сводку.", "Вернусь с итогом."):
            self.assertIsNotNone(gate.PROMISE_RE.search(verb), verb)


class LoopGuardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="lg-test-")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def _env(self, **extra):
        return {"TMPDIR": self.tmp, **extra}

    def test_deny_noop_edit(self):
        p = run_hook("loop_guard.py", {"session_id": "s1", "tool_name": "Edit",
                                       "tool_input": {"file_path": "a", "old_string": "x", "new_string": "x"}},
                     env=self._env())
        self.assertEqual(p.returncode, 0)
        out = json.loads(p.stdout)
        h = out["hookSpecificOutput"]
        self.assertEqual(h["hookEventName"], "PreToolUse")
        self.assertEqual(h["permissionDecision"], "deny")

    def test_gate_off_no_deny_and_no_loop_block(self):
        payload = {"session_id": "s2", "tool_name": "Edit",
                   "tool_input": {"file_path": "a", "old_string": "x", "new_string": "x"}}
        p = run_hook("loop_guard.py", payload, env=self._env(HARNESS_GATE="0"))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))
        # with HARNESS_GATE unset the same payload is denied -> proves the switch works
        p2 = run_hook("loop_guard.py", payload, env=self._env())
        self.assertIn("deny", p2.stdout)

    def test_same_loop_with_env_threshold(self):
        payload = {"session_id": "s3", "tool_name": "Bash", "tool_input": {"command": "echo 1"}}
        blocked = None
        for i in range(1, 4):  # HARNESS_LOOP_SAME_N=3 -> 3rd identical call blocked
            p = run_hook("loop_guard.py", payload, env=self._env(HARNESS_LOOP_SAME_N="3"))
            if p.returncode == 2:
                blocked = i
                break
        self.assertEqual(blocked, 3)

    def test_agent_id_isolation(self):
        payload = {"session_id": "s4", "tool_input": {"command": "echo 1"}, "tool_name": "Bash"}
        for _ in range(3):
            run_hook("loop_guard.py", {**payload, "agent_id": "agentA"}, env=self._env(HARNESS_LOOP_SAME_N="3"))
        p = run_hook("loop_guard.py", {**payload, "agent_id": "agentB"}, env=self._env(HARNESS_LOOP_SAME_N="3"))
        self.assertEqual(p.returncode, 0)  # agentB has its own history despite the same session_id

    def test_broken_env_fails_open(self):
        # HARNESS_LOOP_SAME_N="abc" must not kill the hook: fallback to the default 8
        payload = {"session_id": "s5", "tool_name": "Bash", "tool_input": {"command": "echo 1"}}
        for i in range(1, 9):
            p = run_hook("loop_guard.py", payload, env=self._env(HARNESS_LOOP_SAME_N="abc"))
            self.assertNotIn("Traceback", p.stderr)
            if p.returncode == 2:
                self.assertEqual(i, 8)
                break
        else:
            self.fail("no block at the default threshold 8")

    def test_edit_missing_fields_not_denied(self):
        # no old_string/new_string at all: None == None is NOT a no-op deny (InputValidationError does that)
        for inp in ({}, {"file_path": "a"}, {"file_path": "a", "old_string": "x"},
                    {"file_path": "a", "new_string": None}):
            p = run_hook("loop_guard.py", {"session_id": "s6", "tool_name": "Edit", "tool_input": inp},
                         env=self._env())
            self.assertEqual((p.returncode, p.stdout), (0, ""), inp)


class PreCompactTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="pc-test-")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def test_plain_stdout_and_no_harness_dir(self):
        p = run_hook("precompact.py", {"cwd": self.tmp, "hook_event_name": "PreCompact", "trigger": "auto"})
        self.assertEqual(p.returncode, 0)
        self.assertLessEqual(len(p.stdout), 4000)
        self.assertNotIn("hookSpecificOutput", p.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".harness")))  # nothing created in a clean project

    def test_brief_in_stdout_no_disk_write_even_with_harness(self):
        os.makedirs(os.path.join(self.tmp, ".harness"))
        with open(os.path.join(self.tmp, ".harness", "task.md"), "w", encoding="utf-8") as f:
            f.write("# Task\nStatus: IN PROGRESS\nGoal: test goal\n")
        subprocess.run(["git", "init", "-q"], cwd=self.tmp, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=self.tmp, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=self.tmp, check=True)
        with open(os.path.join(self.tmp, "touched.txt"), "w", encoding="utf-8") as f:
            f.write("base\n")
        subprocess.run(["git", "add", "touched.txt"], cwd=self.tmp, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=self.tmp, check=True)
        with open(os.path.join(self.tmp, "touched.txt"), "w", encoding="utf-8") as f:
            f.write("changed\n")
        with open(os.path.join(self.tmp, "new_untracked.txt"), "w", encoding="utf-8") as f:
            f.write("new\n")
        p = run_hook("precompact.py", {"cwd": self.tmp, "hook_event_name": "PreCompact", "trigger": "manual"})
        self.assertEqual(p.returncode, 0)
        self.assertIn("test goal", p.stdout)               # task.md content reaches the summarizer
        self.assertIn("touched.txt", p.stdout)             # modified file listed
        self.assertIn("new_untracked.txt", p.stdout)       # plain --short lists top-level untracked
        self.assertIn("--- git status --short ---", p.stdout)
        self.assertLessEqual(len(p.stdout), 4000)
        self.assertEqual(os.listdir(os.path.join(self.tmp, ".harness")), ["task.md"])  # stdout only, nothing written

    def test_broken_input_fails_open(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "precompact.py")],
                           input="not-json", capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(p.returncode, 0)


class BadCallTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bc-test-")

    def tearDown(self):
        subprocess.run(["rm", "-rf", self.tmp])

    def _env(self, **extra):
        return {"TMPDIR": self.tmp, **extra}

    @staticmethod
    def _batch(session, calls):
        return {"session_id": session, "hook_event_name": "PostToolBatch", "tool_calls": calls}

    def test_resp_text_shapes(self):
        self.assertEqual(gate_bad.resp_text("plain"), "plain")
        self.assertEqual(gate_bad.resp_text([{"type": "text", "text": "a"}, "b"]), "a\nb")
        self.assertEqual(gate_bad.resp_text({"text": "t"}), "t")
        self.assertEqual(gate_bad.resp_text({"content": [{"type": "text", "text": "c"}]}), "c")
        self.assertIn("k", gate_bad.resp_text({"k": 1}))

    def test_reject_only_inside_tool_use_error(self):
        bad = {"tool_name": "Foo", "tool_response": "<tool_use_error>Error: No such tool available: Foo</tool_use_error>"}
        self.assertTrue(gate_bad.is_rejected(bad["tool_response"]))
        # the same words in ordinary Read output (e.g. reading bad_call.py itself) must NOT trigger
        ok = {"tool_name": "Read", "tool_response": "1\tError: No such tool available: Foo\n2\tInputValidationError"}
        self.assertFalse(gate_bad.is_rejected(ok["tool_response"]))

    def test_unwrapped_permission_deny(self):
        # probe_final1 (2.1.311): settings deny arrives unwrapped, no <tool_use_error> tag
        deny = {"tool_name": "Bash",
                "tool_response": "Permission to use Bash with command pkill -f test_xyz has been denied."}
        self.assertTrue(gate_bad.is_rejected(deny["tool_response"]))
        p1 = run_hook("bad_call.py", self._batch("g6", [deny]), env=self._env())
        self.assertEqual((p1.returncode, p1.stdout), (0, ""))  # streak 1: silent
        p2 = run_hook("bad_call.py", self._batch("g6", [deny]), env=self._env())
        self.assertIn("additionalContext", p2.stdout)          # streak 2: hint

    def test_wrapped_permission_deny(self):
        wrapped = {"tool_name": "Bash",
                   "tool_response": "<tool_use_error>Permission for this Bash was denied</tool_use_error>"}
        self.assertTrue(gate_bad.is_rejected(wrapped["tool_response"]))

    def test_numbered_read_output_not_deny(self):
        # Read output with line numbers must not trip DENY_RE even when a line looks like a deny
        read = {"tool_name": "Read",
                "tool_response": "   1\tPermission to use Workflow has been denied."}
        self.assertFalse(gate_bad.is_rejected(read["tool_response"]))

    def test_gate_off(self):
        p = run_hook("bad_call.py", self._batch("g0", [{"tool_name": "X",
                        "tool_response": "<tool_use_error>InputValidationError</tool_use_error>"}]),
                     env=self._env(HARNESS_GATE="0"))
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, "", ""))

    def test_hint_at_2(self):
        bad = {"tool_name": "Edit", "tool_response": "<tool_use_error>InputValidationError: Edit failed due to "
                                                     "the problem \"old_string not found\"</tool_use_error>"}
        p1 = run_hook("bad_call.py", self._batch("g1", [bad]), env=self._env())
        self.assertEqual((p1.returncode, p1.stdout), (0, ""))  # streak 1: silent
        p2 = run_hook("bad_call.py", self._batch("g1", [bad]), env=self._env())
        self.assertEqual(p2.returncode, 0)
        out = json.loads(p2.stdout)
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("file_path", ctx)
        self.assertIn("Read", ctx)
        # only native tool names are suggested
        for name in ("Read", "Edit", "Write", "Bash", "Glob", "Grep"):
            self.assertIn(name, ctx)

    def test_read_interlude_preserves_streak(self):
        bad = {"tool_name": "Edit", "tool_response": "<tool_use_error>InputValidationError: Edit failed due to "
                                                     "the problem \"old_string not found\"</tool_use_error>"}
        run_hook("bad_call.py", self._batch("g2", [bad]), env=self._env())          # streak 1
        run_hook("bad_call.py", self._batch("g2", [{"tool_name": "Read", "tool_response": "1\tx"}]),
                 env=self._env())                                                    # clean Read: preserve
        p = run_hook("bad_call.py", self._batch("g2", [bad]), env=self._env())      # streak 2 -> hint
        self.assertIn("additionalContext", p.stdout)

    def test_bash_interlude_resets_streak(self):
        bad = {"tool_name": "Edit", "tool_response": "<tool_use_error>InputValidationError: Edit failed due to "
                                                     "the problem \"old_string not found\"</tool_use_error>"}
        run_hook("bad_call.py", self._batch("g3", [bad]), env=self._env())          # streak 1
        run_hook("bad_call.py", self._batch("g3", [{"tool_name": "Bash", "tool_response": "ok"}]),
                 env=self._env())                                                    # clean Bash: reset
        p = run_hook("bad_call.py", self._batch("g3", [bad]), env=self._env())      # streak 1 again: silent
        self.assertEqual((p.returncode, p.stdout), (0, ""))

    def test_stop_at_6(self):
        bad = {"tool_name": "Edit", "tool_response": "<tool_use_error>InputValidationError: Edit failed due to "
                                                     "the problem \"old_string not found\"</tool_use_error>"}
        last = None
        for _ in range(6):
            last = run_hook("bad_call.py", self._batch("g4", [bad]), env=self._env())
        self.assertEqual(last.returncode, 2)
        self.assertIn("rejected tool batches", last.stderr)
        # measured 14.12 (probe A): exit 2 on PostToolBatch DOES stop the 2.1.311 loop
        # (result.terminal_reason=hook_stopped, no next turn) — so exit 2 stays the stop mechanism.
        # After the stop the state file is cleared: the next batch in the same session starts fresh.
        nxt = run_hook("bad_call.py", self._batch("g4", [bad]), env=self._env())
        self.assertEqual(nxt.returncode, 0)  # streak 1, not >= HINT_AT: silent again

    def test_agent_id_isolation(self):
        bad = {"tool_name": "Edit", "tool_response": "<tool_use_error>InputValidationError</tool_use_error>"}
        # subagent's streak must not leak into main (and vice versa): state is keyed (session_id, agent_id)
        run_hook("bad_call.py", {**self._batch("g5", [bad]), "agent_id": "subA"}, env=self._env())
        run_hook("bad_call.py", {**self._batch("g5", [bad]), "agent_id": "subA"}, env=self._env())
        p = run_hook("bad_call.py", self._batch("g5", [bad]), env=self._env())  # main, no agent_id: streak 1
        self.assertEqual((p.returncode, p.stdout), (0, ""))
        p2 = run_hook("bad_call.py", {**self._batch("g5", [bad]), "agent_id": "subA"}, env=self._env())
        self.assertIn("additionalContext", p2.stdout)  # subA continues its own streak (3 >= HINT_AT)
        # main's key is literally sid__main — the file layout must not collide
        files = os.listdir(os.path.join(self.tmp, "claude-bad-call"))
        self.assertTrue(any(f == "g5__main.json" for f in files), files)
        self.assertTrue(any(f == "g5__subA.json" for f in files), files)


class HooksContractTest(unittest.TestCase):
    """hooks.json <-> v1/scripts contract: valid JSON, every referenced script exists,
    no orphan hook scripts in scripts/ (lib.py is a library, stopdiag.py is run by the skill)."""

    NOT_A_HOOK = {"lib.py", "stopdiag.py"}

    def test_contract(self):
        hooks_path = os.path.join(HERE, "..", "hooks", "hooks.json")
        with open(hooks_path, encoding="utf-8") as f:
            cfg = json.load(f)
        self.assertIn("hooks", cfg)
        referenced = set()
        for event, groups in cfg["hooks"].items():
            for g in groups:
                for h in g["hooks"]:
                    self.assertEqual(h["type"], "command")
                    self.assertGreater(h.get("timeout", 0), 0)
                    for token in h["command"].split():
                        token = token.strip('"')
                        if token.endswith(".py"):
                            name = token.split("/")[-1]
                            referenced.add(name)
                            self.assertTrue(os.path.isfile(os.path.join(SCRIPTS, name)),
                                            f"{event} references missing {name}.py")
        self.assertEqual(referenced, {"start.py", "gate.py", "loop_guard.py", "bad_call.py", "precompact.py"})
        on_disk = {f for f in os.listdir(SCRIPTS)
                   if f.endswith(".py") and f not in self.NOT_A_HOOK and not f.startswith("test_")}
        self.assertEqual(on_disk - referenced, set(), f"orphan hook scripts: {on_disk - referenced}")


if __name__ == "__main__":
    unittest.main()
