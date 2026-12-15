#!/usr/bin/env python3
"""Unit tests for v1/scripts/metrics.py on synthetic transcripts and state dirs.

Every fixture is built in a TemporaryDirectory: metrics.py is read-only, and the tests assert
that it stays read-only (hash before/after).
"""
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
METRICS = os.path.join(ROOT, "scripts", "metrics.py")
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import metrics  # noqa: E402


def rec(ts, **kw):
    r = {"timestamp": ts}
    r.update(kw)
    return r


def tool_use(ts, name, inp):
    return rec(ts, type="assistant", message={"role": "assistant",
                                               "content": [{"type": "tool_use", "name": name, "input": inp,
                                                           "id": "t%s" % ts}]})


def tool_result(ts, text, is_error=False):
    return rec(ts, type="user", message={"role": "user",
                                         "content": [{"type": "tool_result", "tool_use_id": "t", "content": text,
                                                     "is_error": is_error}]})


def digest(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def compact(ts):
    return rec(ts, type="user", isCompactSummary=True, message={"role": "user", "content": "summary"})


class SyntheticBase(unittest.TestCase):
    def transcript(self, records):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "session.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        return path

    def run_cli(self, *args):
        p = subprocess.run([sys.executable, METRICS] + list(args), capture_output=True, text=True)
        return p


class TranscriptCountersTests(SyntheticBase):
    def test_counts_tools_errors_bytes_and_duplicates(self):
        path = self.transcript([
            tool_use("2026-12-15T10:00:00.000Z", "Read", {"file_path": "a.py"}),
            tool_result("2026-12-15T10:00:01.000Z", "0123456789"),           # 10 bytes
            tool_use("2026-12-15T10:00:02.000Z", "Read", {"file_path": "a.py"}),   # exact duplicate
            tool_use("2026-12-15T10:00:03.000Z", "Read", {"file_path": "a.py", "offset": 20}),  # different key
            tool_result("2026-12-15T10:00:04.000Z", "python3: can't open file '/x/y.py'", is_error=True),
            tool_use("2026-12-15T10:00:05.000Z", "Bash", {"command": "make"}),
            tool_result("2026-12-15T10:00:06.000Z", [{"type": "text", "text": "ok"}]),
        ])
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["tool_calls"], 4)
        self.assertEqual(m["tool_calls_by_name"], {"Read": 3, "Bash": 1})
        self.assertEqual(m["tool_result_count"], 3)
        self.assertEqual(m["tool_result_bytes"], 10 + len("python3: can't open file '/x/y.py'") + 2)
        self.assertEqual(m["is_error"], 1)
        self.assertEqual(m["cant_open"], 1)
        self.assertEqual(m["duplicate_reads"], 1)          # 3 calls, 2 unique keys
        self.assertEqual(m["unique_read_targets"], 2)
        self.assertEqual(m["compactions"], 0)
        self.assertEqual(m["post_compact_15m_share"], 0.0)
        self.assertEqual(m["calls_per_life_between_compacts"], [4])

    def test_post_compact_window_and_lives(self):
        # c1 at 10:30; calls: 1 before c1, 3 Read/Bash within 15 min, 1 at 16 min (outside),
        # c2 at 11:00, then 1 Read at 11:05 (inside) and 1 Task (not an orientation tool) at 11:06.
        path = self.transcript([
            tool_use("2026-12-15T10:00:00.000Z", "Bash", {"command": "pre"}),
            compact("2026-12-15T10:30:00.000Z"),
            tool_use("2026-12-15T10:31:00.000Z", "Read", {"file_path": "a.py"}),
            tool_use("2026-12-15T10:40:00.000Z", "Bash", {"command": "ls"}),
            tool_use("2026-12-15T10:44:59.000Z", "Grep", {"pattern": "x"}),
            tool_use("2026-12-15T10:46:00.000Z", "Read", {"file_path": "b.py"}),   # 16 min: outside
            compact("2026-12-15T11:00:00.000Z"),
            tool_use("2026-12-15T11:05:00.000Z", "Read", {"file_path": "a.py"}),
            tool_use("2026-12-15T11:06:00.000Z", "Task", {"prompt": "x"}),
        ])
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["compactions"], 2)
        self.assertEqual(m["post_compact_15m_calls"], 4)     # Grep at 14m59s in, Read at 16m out, Task never counted
        self.assertEqual(m["calls_after_first_compaction"], 6)
        self.assertEqual(m["post_compact_15m_share"], round(100.0 * 4 / 6, 1))
        self.assertEqual(m["calls_per_life_between_compacts"], [1, 4, 2])

    def test_broken_lines_and_missing_timestamps_do_not_crash(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "s.jsonl")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json}\n")
            f.write(json.dumps(tool_use("nonsense", "Read", {"file_path": "a"})) + "\n")
            f.write(json.dumps(rec("2026-12-15T10:00:00.000Z", type="assistant",
                                      message="a plain string, not a dict")) + "\n")
            f.write("\n")
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["parse_errors"], 1)
        self.assertEqual(m["tool_calls"], 1)
        self.assertEqual(m["tool_result_count"], 0)
        self.assertEqual(m["calls_after_first_compaction"], 0)

    def test_missing_transcript_is_not_an_error(self):
        m = metrics.transcript_metrics("/nonexistent/none.jsonl")
        self.assertEqual(m["records"], 0)
        self.assertEqual(m["tool_calls"], 0)


class ToolUseDedupTests(SyntheticBase):
    """Paired .jsonl records can repeat the same tool_use block with the same id: it must be
    counted once (tools, tool_ts, read_keys). Blocks with id=None keep the old semantics."""

    def test_same_tool_use_id_counted_once(self):
        t = tool_use("2026-12-15T10:00:00.000Z", "Read", {"file_path": "a.py"})
        path = self.transcript([t, dict(t),  # the exact same block echoed by a paired record
                                tool_result("2026-12-15T10:00:01.000Z", "0123456789")])
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["tool_calls"], 1)
        self.assertEqual(m["tool_calls_by_name"], {"Read": 1})
        self.assertEqual(m["duplicate_reads"], 0)   # not 1: the repeat is the same call, not a second one
        self.assertEqual(m["unique_read_targets"], 1)

    def test_blocks_without_id_are_not_deduped(self):
        def noid(ts, inp):
            return rec(ts, type="assistant", message={"role": "assistant",
                        "content": [{"type": "tool_use", "name": "Read", "input": inp}]})
        path = self.transcript([noid("2026-12-15T10:00:00.000Z", {"file_path": "a.py"}),
                                noid("2026-12-15T10:00:01.000Z", {"file_path": "a.py"})])
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["tool_calls"], 2)
        self.assertEqual(m["duplicate_reads"], 1)


class ReadEconomyTests(SyntheticBase):
    """16.12 stage B: per-path repeats, range overlap, post-compact repeats, allow-large usage.
    duplicate_reads keeps its old meaning (identical full tool_input) — asserted here too."""

    def call(self, ts, inp, result):
        return [rec(ts, type="assistant", message={"role": "assistant",
                    "content": [{"type": "tool_use", "name": "Read", "input": inp, "id": "u" + ts}]}),
                rec(ts[:-6] + "01Z", type="user", message={"role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "u" + ts, "content": result}]})]

    def test_overlap_and_re_read_bytes(self):
        path = self.transcript(
            self.call("2026-12-15T10:00:00Z", {"file_path": "a.py"}, "x" * 100) +
            self.call("2026-12-15T10:01:00Z", {"file_path": "a.py", "offset": 10, "limit": 5},
                      "y" * 50) +                                    # 5 of 5 requested lines overlap
            self.call("2026-12-15T10:02:00Z", {"file_path": "a.py", "offset": 3000, "limit": 10},
                      "z" * 20))                                     # no overlap with [1..2000]
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["read_path_repeats"], 2)
        self.assertEqual(m["read_overlap_lines"], 5)
        self.assertEqual(m["re_read_bytes_est"], 50 * 5 // 5)
        self.assertEqual(m["post_compact_read_repeats"], 0)

    def test_post_compact_repeats_allow_large_and_cap_hits(self):
        path = self.transcript(
            self.call("2026-12-15T10:00:00Z", {"file_path": "a.py"}, "x" * 10) +
            [compact("2026-12-15T10:30:00Z")] +
            self.call("2026-12-15T10:31:00Z", {"file_path": "a.py"}, "x" * 10) +   # repeat after compact
            self.call("2026-12-15T10:32:00Z", {"file_path": "c.py", "allow_large": True}, "big") +
            self.call("2026-12-15T10:33:00Z", {"file_path": "d.py"},
                      "File content (3402 tokens) exceeds maximum allowed tokens (2500)."))
        m = metrics.transcript_metrics(path)
        self.assertEqual(m["read_path_repeats"], 1)
        self.assertEqual(m["post_compact_read_repeats"], 1)
        self.assertEqual(m["allow_large_reads"], 1)
        self.assertEqual(m["read_cap_hits"], 1)
        self.assertEqual(m["duplicate_reads"], 1)  # old semantics intact: the two identical a.py calls


class ProjectObserverTests(SyntheticBase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.addCleanup(self.d.cleanup)
        self.root = self.d.name
        self.state = os.path.join(self.root, ".harness", "state")
        os.makedirs(self.state)

    def write_state(self, name, records):
        with open(os.path.join(self.state, name), "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")

    def test_verify_off_without_script(self):
        m = metrics.project_metrics(self.root)
        self.assertEqual(m["verify"], "OFF")
        self.assertIn("no .harness/verify", m["verify_note"])
        self.assertIn("logging enabled", m["guard"])

    def test_verify_off_when_not_executable(self):
        p = os.path.join(self.root, ".harness", "verify")
        with open(p, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(p, 0o644)
        self.assertEqual(metrics.project_metrics(self.root)["verify"], "OFF")
        os.chmod(p, 0o755)
        self.assertEqual(metrics.project_metrics(self.root)["verify"], "ON")

    def test_guard_off_without_harness_dir(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        m = metrics.project_metrics(other.name)
        self.assertTrue(m["guard"].startswith("OFF"))
        self.assertEqual(m["gate_records"], 0)

    def test_blocks_and_gave_up_are_counted_from_gate_jsonl(self):
        self.write_state("gate.jsonl", [
            {"ts": "x", "result": "PASS", "kind": "verify", "secs": 0.4},
            {"ts": "x", "result": "FAIL", "kind": "verify", "secs": 106.6},
            {"ts": "x", "result": "BLOCK", "kind": "detector:truncated_leadin"},
            {"ts": "x", "result": "GAVE_UP", "kind": "detector:truncated_leadin", "attempt": 4},
        ])
        m = metrics.project_metrics(self.root)
        self.assertEqual(m["blocks"], 2)          # FAIL + BLOCK
        self.assertEqual(m["gave_up"], 1)
        self.assertEqual(m["verify_fail_records"], 1)
        self.assertEqual(m["gate_kind_results"], {"verify/PASS": 1, "verify/FAIL": 1,
                                                  "detector:truncated_leadin/BLOCK": 1,
                                                  "detector:truncated_leadin/GAVE_UP": 1})
        self.assertEqual(m["verify_secs"], {"n": 2, "median": 106.6, "max": 106.6, "sum": 107.0})

    def test_stop_payload_decision_and_detector_reasons(self):
        self.write_state("stop_payload.jsonl", [
            {"decision": None, "seen_len": 0},
            {"decision": "detector:truncated_leadin"},
            {"decision": "detector:truncated_leadin;task_incomplete"},
            {"decision": "detector:empty_turn"},
        ])
        m = metrics.project_metrics(self.root)
        self.assertEqual(m["stop_payload_records"], 4)
        self.assertEqual(m["stop_decisions"], {"None": 1, "detector:truncated_leadin": 1,
                                               "detector:truncated_leadin;task_incomplete": 1,
                                               "detector:empty_turn": 1})
        self.assertEqual(m["stop_detector_reasons"], {"truncated_leadin": 2, "empty_turn": 1,
                                                     "task_incomplete": 1})

    def test_guard_interventions_and_legacy_stopfailure(self):
        self.write_state("guard.jsonl", [{"reason": "same_tool", "action": "deny"},
                                         {"reason": "noop_edit", "action": "deny"}])
        self.write_state("stopfailure.jsonl", [{"hookEventName": "StopFailure", "error": "server_error"}])
        m = metrics.project_metrics(self.root)
        self.assertEqual(m["guard"], "ON")
        self.assertEqual(m["guard_interventions"], 2)
        self.assertEqual(m["guard_reasons"], {"same_tool": 1, "noop_edit": 1})
        self.assertEqual(m["stopfailure_records"], 1)
        self.assertIn("legacy", m["stopfailure_legacy"])

    def test_state_gate_session_keys(self):
        with open(os.path.join(self.state, "gate.json"), "w") as f:
            json.dump({"base": {"s1": "abc", "s2": "def"}, "fails": {"s1": 2}, "det_fails": {"s1": 1, "s2": 1}}, f)
        m = metrics.project_metrics(self.root)
        self.assertEqual(m["state_session_keys"], 2)
        self.assertEqual(m["state_open_fails"], 1)       # verify's budget: one session
        self.assertEqual(m["state_open_det_fails"], 2)   # the detectors' budget is reported separately


class ReadOnlyCliTests(SyntheticBase):
    def test_cli_reports_observer_and_does_not_touch_project(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        root = d.name
        state = os.path.join(root, ".harness", "state")
        os.makedirs(state)
        with open(os.path.join(state, "gate.jsonl"), "w") as f:
            f.write(json.dumps({"result": "PASS", "kind": "verify", "secs": 1.0}) + "\n")
        before = sorted(os.listdir(state))
        path = self.transcript([tool_use("2026-12-15T10:00:00.000Z", "Read", {"file_path": "a"})])
        p = self.run_cli("--project", root, "--transcript", path)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("observer: verify=OFF", p.stdout)
        self.assertIn("guard=ON (logging enabled, no guard.jsonl yet)", p.stdout)
        self.assertIn("tool_calls=1", p.stdout)
        self.assertIn("duplicate_reads=0 of 1 Read calls", p.stdout)
        self.assertEqual(sorted(os.listdir(state)), before)      # nothing written
        self.assertTrue(all(os.path.getmtime(os.path.join(state, n)) < 1e18 for n in before))

    def test_cli_json_output(self):
        path = self.transcript([tool_use("2026-12-15T10:00:00.000Z", "Bash", {"command": "x"})])
        with tempfile.TemporaryDirectory() as root:
            p = self.run_cli("--project", root, "--transcript", path, "--json")
            self.assertEqual(p.returncode, 0, p.stderr)
            out = json.loads(p.stdout)
            self.assertEqual(out["transcript"]["tool_calls"], 1)
            self.assertEqual(out["project"]["gate_records"], 0)

    def test_cli_bad_paths_exit_2(self):
        p = self.run_cli("--project", "/nonexistent/dir")
        self.assertEqual(p.returncode, 2)
        self.assertIn("no such project dir", p.stderr)
        p = self.run_cli("--project", os.path.dirname(ROOT), "--transcript", "/nonexistent/t.jsonl")
        self.assertEqual(p.returncode, 2)
        self.assertIn("no such transcript", p.stderr)

    def test_missing_transcript_flag_is_allowed(self):
        with tempfile.TemporaryDirectory() as root:
            p = self.run_cli("--project", root)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("transcript: not given", p.stdout)


def pair(ts, name, inp, text, is_error=False):
    """tool_use + its tool_result, ids matched: --breakdown attributes a result to a tool."""
    i = "t%s" % ts
    use = rec(ts, type="assistant", message={"role": "assistant",
                                             "content": [{"type": "tool_use", "name": name, "input": inp, "id": i}]})
    res = rec(ts, type="user", message={"role": "user",
                                        "content": [{"type": "tool_result", "tool_use_id": i, "content": text,
                                                    "is_error": is_error}]})
    return [use, res]


class BreakdownTests(SyntheticBase):
    def fixture(self):
        calls = [
            pair("2026-12-15T10:00:01.000Z", "Bash", {"command": "pytest -q"}, "Exit code 1\n2 failed", True),
            pair("2026-12-15T10:00:02.000Z", "Bash", {"command": "make"}, "Exit code 2", True),
            pair("2026-12-15T10:00:03.000Z", "Edit", {"file_path": "/p/gone.py"},
                 "<tool_use_error>File does not exist.</tool_use_error>", True),
            pair("2026-12-15T10:00:04.000Z", "Read", {"file_path": "/p/secret"}, "Permission denied", True),
            pair("2026-12-15T10:00:05.000Z", "Bash", {"command": "cat big.log"}, "y" * 5000),
            pair("2026-12-15T10:00:06.000Z", "Read", {"file_path": "/p/small"}, "short"),
        ]
        return self.transcript([r for pair_records in calls for r in pair_records])

    def test_errors_are_grouped_by_tool_and_reason(self):
        m = metrics.transcript_metrics(self.fixture(), breakdown=True)
        self.assertEqual(m["errors_by_tool"], {"Bash": 2, "Edit": 1, "Read": 1})
        reasons = {(e["tool"], e["reason"]): e["n"] for e in m["error_reasons"]}
        self.assertEqual(reasons[("Bash", "non-zero exit")], 2)
        self.assertEqual(reasons[("Edit", "file/path does not exist")], 1)
        self.assertEqual(reasons[("Read", "permission denied")], 1)
        self.assertLessEqual(len(m["error_reasons"]), 5)

    def test_bytes_by_tool_and_big_results(self):
        m = metrics.transcript_metrics(self.fixture(), breakdown=True)
        self.assertEqual(m["bytes_by_tool"]["Bash"], 5000 + len("Exit code 1\n2 failed") + len("Exit code 2"))
        self.assertEqual(m["results_over_4096"]["total"], 1)
        self.assertEqual(m["results_over_4096"]["by_tool"], {"Bash": 1})
        self.assertEqual(m["fattest_results"][0]["tool"], "Bash")
        self.assertIn("cat big.log", m["fattest_results"][0]["label"])

    def test_breakdown_is_off_by_default(self):
        m = metrics.transcript_metrics(self.fixture())
        for key in ("errors_by_tool", "error_reasons", "bytes_by_tool", "fattest_results"):
            self.assertNotIn(key, m)
        self.assertEqual(m["results_over_4096"]["total"], 1)  # the fat count is part of the base report

    def test_cli_breakdown_prints_and_stays_read_only(self):
        path = self.fixture()
        before = digest(path)
        p = self.run_cli("--project", os.path.dirname(ROOT), "--transcript", path, "--breakdown")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("-- breakdown (errors / bytes) --", p.stdout)
        self.assertIn("errors_by_tool: Bash=2, Edit=1, Read=1", p.stdout)
        self.assertIn("tool_results over 4096 B: 1 (Bash=1)", p.stdout)
        self.assertEqual(before, digest(path))
        j = self.run_cli("--project", os.path.dirname(ROOT), "--transcript", path, "--breakdown", "--json")
        self.assertEqual(json.loads(j.stdout)["transcript"]["results_over_4096"]["total"], 1)
        plain = self.run_cli("--project", os.path.dirname(ROOT), "--transcript", path)
        self.assertNotIn("-- breakdown", plain.stdout)
        self.assertIn("tool_results over 4096 B=1", plain.stdout)  # fat count lives in the base report too


class FatAndAttributionTests(SyntheticBase):
    """FAT_KEEP is a real cap (10 largest, not 3, not all), a guard without guard.jsonl is attributed
    by its transcript marker, and an OFF/never-ran oracle is separated from blocks=0."""

    def test_fattest_keeps_exactly_ten_largest(self):
        sizes = [4100 + 10 * i for i in range(12)]          # 12 results, all over FAT_BYTES
        recs = [r for i, s in enumerate(sizes)
                for r in pair("2026-12-15T10:00:%02d.000Z" % i, "Bash", {"command": "cmd%d" % i}, "z" * s)]
        m = metrics.transcript_metrics(self.transcript(recs), breakdown=True)
        self.assertEqual(m["results_over_4096"]["total"], 12)
        self.assertEqual(len(m["fattest_results"]), 10)
        self.assertEqual([r["bytes"] for r in m["fattest_results"]], sorted(sizes, reverse=True)[:10])

    def test_guard_stderr_counted_from_transcript_marker(self):
        path = self.transcript(
            pair("2026-12-15T10:00:01.000Z", "Bash", {"command": "ls"},
                 "Loop guard blocked Bash (same call 3 in a row, block 1/3)") +
            pair("2026-12-15T10:00:02.000Z", "Bash", {"command": "ls -l"}, "ok"))
        self.assertEqual(metrics.transcript_metrics(path)["guard_stderr"], 1)

    def test_guard_template_mentions_are_not_counts(self):
        # a Read of loop_guard.py quotes "Loop guard blocked {name} (...)": a placeholder is not a firing
        path = self.transcript(
            pair("2026-12-15T10:00:01.000Z", "Read", {"file_path": "/p/loop_guard.py"},
                 'msg = f"Loop guard blocked {name} ({kind} in a row). Stop repeating"') +
            pair("2026-12-15T10:00:02.000Z", "Read", {"file_path": "/p/notes.md"},
                 "docs mention the deny header: Loop guard blocked <tool> (...)"))
        self.assertEqual(metrics.transcript_metrics(path)["guard_stderr"], 0)

    def test_guard_echoed_api_blob_counts_once(self):
        # api-request-blob records replay the history: the same tool_use_id must not double-count
        pair_ = pair("2026-12-15T10:00:01.000Z", "Bash", {"command": "ls"},
                     "Loop guard blocked Bash (same call 3 in a row, block 1/3)")
        echo = rec("2026-12-15T10:00:01.500Z", type="api-request-blob", message={"role": "user",
                   "content": [{"type": "tool_result", "tool_use_id": "t2026-12-15T10:00:01.000Z",
                                "content": "Loop guard blocked Bash (same call 3 in a row, block 1/3)"}]})
        path = self.transcript(pair_ + [echo])
        self.assertEqual(metrics.transcript_metrics(path)["guard_stderr"], 1)

    def test_guard_without_log_is_not_claimed_never_fired(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".harness", "state"))
            path = self.transcript(
                pair("2026-12-15T10:00:01.000Z", "Bash", {"command": "ls"},
                     "Loop guard blocked Bash (same call 3 in a row, block 1/3)"))
            p = self.run_cli("--project", root, "--transcript", path)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn("never fired", p.stdout)
            self.assertIn("no guard.jsonl yet", p.stdout)
            self.assertIn("blocks visible in transcript stderr=1", p.stdout)

    def test_oracle_off_is_not_reported_as_clean(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, ".harness", "state"))  # .harness exists, verify/gate do not
            p = self.run_cli("--project", root)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn("oracle: OFF/never ran", p.stdout)
            self.assertIn("ABSENCE of a gate", p.stdout)
            self.assertIn("gate_records=0", p.stdout)


if __name__ == "__main__":
    unittest.main()
