#!/usr/bin/env python3
"""Unit tests for the minimal harness patch (Qwen3.8-Flash-Next tuning, branch qwen38fn-tune):
gate.py leak detector, loop_guard.py deny/HARNESS_GATE/agent isolation, precompact.py plain stdout,
hooks.json <-> scripts contract. All hooks must fail open (exit 0)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(HERE, "..", "scripts")
sys.path.insert(0, SCRIPTS)

import gate  # noqa: E402


def clean_env(**extra):
    """HARNESS_*/CLAUDE_* from a live session (HARNESS_LOOP_SAME_N=3) must not leak into the hooks;
    overrides in `extra` are applied after the strip."""
    e = {k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "CLAUDE_"))}
    e.update(extra)
    return e


def run_hook(script, payload, env=None, cwd=None):
    p = subprocess.run([sys.executable, os.path.join(SCRIPTS, script)],
                       input=json.dumps(payload), capture_output=True, text=True,
                       cwd=cwd, env=clean_env(**(env or {})))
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

    def test_project_dir_env_beats_cwd(self):
        sub = os.path.join(self.tmp, "sub")
        os.makedirs(sub)
        os.makedirs(os.path.join(self.tmp, ".harness"))
        with open(os.path.join(self.tmp, ".harness", "task.md"), "w", encoding="utf-8") as f:
            f.write("# Task\nGoal: from project root\n")
        p = run_hook("precompact.py", {"cwd": sub}, env={"CLAUDE_PROJECT_DIR": self.tmp})
        self.assertIn("from project root", p.stdout)

    def test_truncated_task_is_marked(self):
        os.makedirs(os.path.join(self.tmp, ".harness"))
        with open(os.path.join(self.tmp, ".harness", "task.md"), "w", encoding="utf-8") as f:
            f.write("T" * 3000)
        p = run_hook("precompact.py", {"cwd": self.tmp})
        self.assertIn("[truncated: 500 chars omitted", p.stdout)
        short = os.path.join(self.tmp, ".harness", "task.md")
        with open(short, "w", encoding="utf-8") as f:
            f.write("short\n")
        self.assertNotIn("truncated", run_hook("precompact.py", {"cwd": self.tmp}).stdout)

    def test_broken_input_fails_open(self):
        p = subprocess.run([sys.executable, os.path.join(SCRIPTS, "precompact.py")],
                           input="not-json", capture_output=True, text=True, cwd=self.tmp)
        self.assertEqual(p.returncode, 0)


class HarnessInitSkillContractTest(unittest.TestCase):
    """harness-init must protect the verify script with the one rule form that works (Claude Code permissions docs)."""

    def setUp(self):
        with open(os.path.join(HERE, "..", "skills", "harness-init", "SKILL.md"), encoding="utf-8") as f:
            self.text = f.read()

    def test_edit_deny_form(self):
        self.assertIn('"Edit(**/.harness/verify)"', self.text)
        self.assertNotIn('"Edit(.harness/verify)"', self.text)  # measured: does not cover sub/.harness/verify
        self.assertNotIn("Write(.harness/verify)", self.text)  # Write(path) rules match nothing
        self.assertNotIn("Edit(/.harness/verify)", self.text)  # `/` anchors at the --settings file's directory

    def test_rule_only_on_the_run_created_verify(self):
        self.assertIn("never on a re-run", self.text)


class HooksContractTest(unittest.TestCase):
    """hooks.json <-> v1/scripts contract: valid JSON, every referenced script exists,
    no orphan hook scripts in scripts/ (lib.py is a library, stopdiag.py is run by the skill,
    metrics.py is an operator-facing read-only reporter, never registered as a hook)."""

    NOT_A_HOOK = {"lib.py", "stopdiag.py", "metrics.py"}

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
        self.assertEqual(referenced, {"start.py", "gate.py", "loop_guard.py", "precompact.py"})
        # metrics.py must stay out of the hooks: it is a reporter the operator runs by hand,
        # a hook would make it write cost/state reads into every session's hot path
        with open(hooks_path, encoding="utf-8") as f:
            self.assertNotIn("metrics.py", f.read())
        on_disk = {f for f in os.listdir(SCRIPTS)
                   if f.endswith(".py") and f not in self.NOT_A_HOOK and not f.startswith("test_")}
        self.assertEqual(on_disk - referenced, set(), f"orphan hook scripts: {on_disk - referenced}")


if __name__ == "__main__":
    unittest.main()
