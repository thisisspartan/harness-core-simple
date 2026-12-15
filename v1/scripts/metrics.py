#!/usr/bin/env python3
"""Read-only harness metrics: one report per project, from a session transcript + .harness/state/*.jsonl.

Nothing is written, nothing is executed: this script only reads files and counts.
  python3 v1/scripts/metrics.py --project /path/to/project [--transcript /path/to/session.jsonl] [--breakdown] [--json]

Every number is labelled with where it came from, and an absent observer is reported as an absent
observer: `observer: verify=OFF guard=OFF` means "no measurement happened here", NOT "nothing wrong
happened". A transcript and a state dir are two different epochs and are never merged.

Counters:
  tool_calls / tool_result_bytes / is_error / cant_open / duplicate_reads / compactions /
  post_compact_15m_share   <- transcript
  read economy (16.12): read_path_repeats (same file, any offset) / read_overlap_lines /
  re_read_bytes_est / post_compact_read_repeats / allow_large_reads / read_cap_hits <- transcript
  verify, guard, blocks, gave_up, verify_secs, stop_payload decisions <- .harness/state
"""
import argparse
import collections
import datetime
import heapq
import json
import os
import re
import sys

READ_TOOLS = ("Read",)
ORIENT_TOOLS = ("Read", "Bash", "Glob", "Grep")
CANT_OPEN = "can't open file"
READ_CAP = "exceeds maximum allowed tokens"  # Read refused a file at the token cap
DEFAULT_READ_LIMIT = 2000  # Read's line limit when `limit` is absent
# a real deny names the tool concretely ("... blocked Bash (3 identical calls...)"); source/discussion
# mentions carry "{name}"/"%s" placeholders and must not inflate the count (measured 16.12 on infer-mon)
GUARD_RE = re.compile(r"Loop guard (?:blocked|stopped) [A-Za-z_][A-Za-z0-9_]* \(")
WINDOW_SECS = 900  # 15 minutes after a compaction: the re-orientation window
FAT_BYTES = 4096    # a tool_result bigger than this is what a compact has to throw away
FAT_KEEP = 10       # only the fattest results are kept in memory, not every one


def parse_ts(value):
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def iter_jsonl(path):
    """Yield (record_or_None, ok). A missing file yields nothing. Streaming: a 70 MB transcript
    is never held in memory."""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    yield None
                    continue
                yield rec if isinstance(rec, dict) else None
    except OSError:
        return


def read_jsonl(path, max_lines=None):
    """-> (records, parse_errors). Small state files only."""
    recs, bad = [], 0
    for i, rec in enumerate(iter_jsonl(path)):
        if max_lines is not None and i >= max_lines:
            break
        if rec is None:
            bad += 1
        else:
            recs.append(rec)
    return recs, bad


def block_text(block):
    if isinstance(block, str):
        return block
    if isinstance(block, list):
        out = []
        for sub in block:
            if isinstance(sub, str):
                out.append(sub)
            elif isinstance(sub, dict) and isinstance(sub.get("text"), str):
                out.append(sub["text"])
        return "\n".join(out)
    return ""


def tool_label(inp):
    """What the call was about: a path, a command, a pattern. One line, bounded."""
    if not isinstance(inp, dict):
        return ""
    for key in ("file_path", "command", "pattern", "prompt"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            return " ".join(v.split())[:100]
    return ""


def error_class(text):
    """First meaningful line of an error result, bucketed so 295 errors become a few categories."""
    first = ""
    for line in (text or "").splitlines():
        if line.strip():
            first = line.strip()
            break
    low = first.lower()
    if "no such file or directory" in low:
        return "no such file or directory"
    if "can't open file" in low:
        return "python can't open file"
    if "permission denied" in low:
        return "permission denied"
    if "command not found" in low:
        return "command not found"
    if "blocked:" in low:
        return "blocked by harness/permission rule"
    if "the user doesn't want to proceed" in low:
        return "user rejected the tool use"
    if low.startswith("exit code") or "non-zero exit" in low:
        return "non-zero exit"
    if "traceback (most recent call last)" in low:
        last = ""
        for line in (text or "").splitlines():
            s = line.strip()
            if re.match(r"^\w+(\.\w+)*(Error|Exception)\b", s):
                last = s
        return "traceback: %s" % (last[:60] or "?")
    if "unit tests failed" in low or "failed (" in low:
        return "unittest failures"
    if "timed out" in low or "timeout" in low:
        return "timeout"
    if "does not exist" in low:
        return "file/path does not exist"
    return first[:70] or "<empty>"


def read_economy(reads, read_sizes, first_compact):
    """Per-path repeat reads (offset-insensitive) and the re-fetched content estimate.
    Read ranges are line windows (offset or 1, limit or DEFAULT_READ_LIMIT); a repeat counts
    result_bytes x (overlapping requested lines / requested lines). allow_large reads have an
    unknown range and enter the accounting as DEFAULT_READ_LIMIT lines. post_compact_repeats
    counts repeats whose call landed at or after the FIRST compaction."""
    repeats = overlap_lines = post_compact = est_bytes = 0
    for entries in reads.values():
        merged = []
        for i, (dt, inp, uid) in enumerate(entries):
            lo = inp.get("offset") or 1
            length = inp.get("limit") or DEFAULT_READ_LIMIT
            hi = lo + length - 1
            if i > 0:
                ov = sum(max(0, min(hi, m[1]) - max(lo, m[0]) + 1) for m in merged)
                repeats += 1
                overlap_lines += ov
                est_bytes += read_sizes.get(uid, 0) * ov // max(length, 1)
                if first_compact and dt and dt >= first_compact:
                    post_compact += 1
            out = []
            for l, h in sorted(merged + [[lo, hi]]):
                if out and l <= out[-1][1] + 1:
                    out[-1][1] = max(out[-1][1], h)
                else:
                    out.append([l, h])
            merged = out
    return {"repeats": repeats, "overlap_lines": overlap_lines,
            "re_read_bytes_est": est_bytes, "post_compact_repeats": post_compact}


def transcript_metrics(path, breakdown=False):
    """One pass over a session transcript. No file is modified."""
    m = {"transcript": path}
    records = bad = 0
    tools = collections.Counter()
    read_keys = collections.Counter()
    reads = collections.defaultdict(list)  # file_path -> [(dt, input, tool_use_id)], call order
    read_sizes = {}                        # tool_use_id -> bytes of its Read result
    allow_large = read_cap_hits = 0
    result_count = result_bytes = errors = cant_open = 0
    tool_ts = []          # (dt, tool_name) for the post-compact window
    compacts = []         # dt of every compaction marker
    calls = {}            # tool_use.id -> (tool_name, label): what the matching result belongs to
    bytes_by_tool = collections.Counter()
    big_results = collections.Counter()
    fat = []              # heap: the FAT_KEEP fattest results seen so far
    err_by_tool = collections.Counter()
    err_reasons = collections.Counter()
    guard_blocked = 0       # tool_results whose text is a loop_guard deny (stderr marker, no guard.jsonl needed)
    guard_ids = set()       # api-request-blob records echo the same deny back: count each tool_use_id once
    seen_tool_ids = set()   # paired .jsonl records repeat the same tool_use block: count each tool_use id once
    for r in iter_jsonl(path):
        records += 1
        if r is None:
            bad += 1
            continue
        if r.get("isCompactSummary"):
            dt = parse_ts(r.get("timestamp"))
            if dt:
                compacts.append(dt)
        msg = r.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        blocks = content if isinstance(content, list) else [content]
        dt = parse_ts(r.get("timestamp"))
        for b in blocks:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use":
                tid = b.get("id")
                if tid is not None:
                    if tid in seen_tool_ids:
                        continue  # a paired record repeats the same tool_use block: count it once
                    seen_tool_ids.add(tid)
                name = b.get("name") or "?"
                tools[name] += 1
                if dt:
                    tool_ts.append((dt, name))
                calls[b.get("id")] = (name, tool_label(b.get("input")))
                if name in READ_TOOLS:
                    rinp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    read_keys[json.dumps(rinp, sort_keys=True, ensure_ascii=False)] += 1
                    reads[rinp.get("file_path") or rinp.get("path") or "?"].append((dt, rinp, b.get("id")))
                    if rinp.get("allow_large"):
                        allow_large += 1
            elif b.get("type") == "tool_result":
                result_count += 1
                text = block_text(b.get("content"))
                size = len(text.encode("utf-8", "replace"))
                result_bytes += size
                if b.get("is_error"):
                    errors += 1
                if CANT_OPEN in text:
                    cant_open += 1
                if GUARD_RE.search(text):
                    gid = b.get("tool_use_id")
                    if gid is None or gid not in guard_ids:
                        guard_ids.add(gid)
                        guard_blocked += 1
                name, label = calls.get(b.get("tool_use_id"), ("?", ""))
                if name in READ_TOOLS:
                    read_sizes[b.get("tool_use_id")] = size
                if READ_CAP in text:
                    read_cap_hits += 1
                if size > FAT_BYTES:
                    big_results[name] += 1
                    if breakdown:
                        heapq.heappush(fat, (size, name, label))
                        if len(fat) > FAT_KEEP:
                            heapq.heappop(fat)
                if breakdown:
                    bytes_by_tool[name] += size
                    if b.get("is_error"):
                        err_by_tool[name] += 1
                        err_reasons[(name, error_class(text))] += 1
    total_tools = sum(tools.values())
    dup_reads = sum(c - 1 for c in read_keys.values() if c > 1)  # unchanged: identical full tool_input
    econ = read_economy(reads, read_sizes, min(compacts) if compacts else None)
    m.update({
        "records": records,
        "parse_errors": bad,
        "tool_calls": total_tools,
        "tool_calls_by_name": dict(tools.most_common()),
        "tool_result_count": result_count,
        "tool_result_bytes": result_bytes,
        "is_error": errors,
        "is_error_share": round(100.0 * errors / result_count, 1) if result_count else 0.0,
        "cant_open": cant_open,
        "duplicate_reads": dup_reads,
        "unique_read_targets": len(read_keys),
        "read_calls": sum(read_keys.values()),
        "read_path_repeats": econ["repeats"],
        "read_overlap_lines": econ["overlap_lines"],
        "re_read_bytes_est": econ["re_read_bytes_est"],
        "post_compact_read_repeats": econ["post_compact_repeats"],
        "allow_large_reads": allow_large,
        "read_cap_hits": read_cap_hits,
        "compactions": len(compacts),
        "guard_stderr": guard_blocked,
        "results_over_4096": {"total": sum(big_results.values()),
                              "by_tool": dict(big_results.most_common())},
    })
    marks = sorted(compacts)
    window = datetime.timedelta(seconds=WINDOW_SECS)
    # lives = the stretches between compactions: [start,c1), [c1,c2), ... [cn,end]
    edges = marks + [None]
    per_life, prev = [], None
    for edge in edges:
        per_life.append(sum(1 for t, _ in tool_ts
                            if (prev is None or t >= prev) and (edge is None or t < edge)))
        prev = edge
    orient = sum(1 for dt, name in tool_ts
                 if name in ORIENT_TOOLS and any(c <= dt <= c + window for c in marks))
    after_first = sum(1 for dt, _ in tool_ts if marks and dt >= marks[0])
    m["post_compact_15m_calls"] = orient
    m["calls_after_first_compaction"] = after_first
    m["post_compact_15m_share"] = round(100.0 * orient / after_first, 1) if after_first else 0.0
    m["calls_per_life_between_compacts"] = per_life
    if breakdown:
        m["errors_by_tool"] = dict(err_by_tool.most_common())
        m["error_reasons"] = [{"tool": t, "reason": r, "n": n}
                              for (t, r), n in err_reasons.most_common(5)]
        m["bytes_by_tool"] = {k: v for k, v in bytes_by_tool.most_common()}
        m["fattest_results"] = [{"bytes": s, "tool": t, "label": lb} for s, t, lb in sorted(fat, reverse=True)]
    return m


def project_metrics(root):
    """Everything the harness itself recorded about this project. Read-only."""
    m = {"project": root}
    state = os.path.join(root, ".harness", "state")
    verify = os.path.join(root, ".harness", "verify")
    if not os.path.isfile(verify):
        m["verify"], m["verify_note"] = "OFF", "no .harness/verify"
    elif not os.access(verify, os.X_OK):
        m["verify"], m["verify_note"] = "OFF", ".harness/verify is not executable"
    else:
        m["verify"], m["verify_note"] = "ON", verify
    guard_log = os.path.join(state, "guard.jsonl")
    if os.path.isfile(guard_log):
        m["guard"] = "ON"
    elif os.path.isdir(os.path.join(root, ".harness")):
        # No guard.jsonl only proves the guard logged nothing; whether it blocked anything is visible
        # in the transcript (report() adds guard_stderr there). "never fired" would be an overclaim.
        m["guard"] = "ON (logging enabled, no guard.jsonl yet)"
    else:
        m["guard"] = "OFF (no .harness/ dir: loop_guard logs nowhere)"

    gate, _ = read_jsonl(os.path.join(state, "gate.jsonl"))
    results = collections.Counter(g.get("result") for g in gate)
    secs = sorted(g.get("secs") for g in gate if isinstance(g.get("secs"), (int, float)))
    kind_results = collections.Counter((g.get("kind"), g.get("result")) for g in gate if g.get("kind"))
    m["gate_records"] = len(gate)
    m["gate_results"] = dict(results.most_common())
    m["blocks"] = results.get("FAIL", 0) + results.get("BLOCK", 0)
    m["gave_up"] = results.get("GAVE_UP", 0)
    m["gate_kind_results"] = {"%s/%s" % (k, r): c for (k, r), c in kind_results.most_common()}
    if secs:
        m["verify_secs"] = {"n": len(secs), "median": secs[len(secs) // 2], "max": secs[-1],
                            "sum": round(sum(secs), 1)}
    m["verify_fail_records"] = kind_results.get(("verify", "FAIL"), 0)

    payloads, _ = read_jsonl(os.path.join(state, "stop_payload.jsonl"))
    dec = collections.Counter((p.get("decision") if p.get("decision") is not None else "None") for p in payloads)
    reasons = collections.Counter()
    for p in payloads:
        d = p.get("decision")
        if isinstance(d, str) and d.startswith("detector:"):
            for reason in d[len("detector:"):].split(";"):
                reasons[reason] += 1
    m["stop_payload_records"] = len(payloads)
    m["stop_decisions"] = dict(dec.most_common())
    m["stop_detector_reasons"] = dict(reasons.most_common())

    guard_recs, _ = read_jsonl(guard_log)
    m["guard_interventions"] = len(guard_recs)
    m["guard_actions"] = dict(collections.Counter(g.get("action") for g in guard_recs).most_common())
    m["guard_reasons"] = dict(collections.Counter(g.get("reason") for g in guard_recs).most_common())

    errors_recs, _ = read_jsonl(os.path.join(state, "gate_errors.jsonl"))
    m["gate_errors"] = len(errors_recs)
    sf, _ = read_jsonl(os.path.join(state, "stopfailure.jsonl"))
    m["stopfailure_records"] = len(sf)
    m["stopfailure_legacy"] = (len(sf) > 0 and
                               "the StopFailure hook (stopfail.py) was removed 14.12: these records are legacy")
    state_file = os.path.join(state, "gate.json")
    if os.path.isfile(state_file):
        try:
            with open(state_file, encoding="utf-8") as f:
                st = json.load(f)
            m["state_session_keys"] = len(st.get("base") or {})
            m["state_open_fails"] = len(st.get("fails") or {})          # verify runs that failed
            m["state_open_det_fails"] = len(st.get("det_fails") or {})  # no-Oracle detector that gave up
        except (OSError, ValueError):
            m["state_parse_error"] = True
    return m


def breakdown_lines(tm):
    """Where the errors and the bytes actually came from."""
    lines = ["errors_by_tool: %s" % ", ".join("%s=%d" % kv for kv in tm["errors_by_tool"].items())]
    lines.append("top error reasons:")
    for e in tm["error_reasons"]:
        lines.append("  %5d  %-14s %s" % (e["n"], e["tool"], e["reason"]))
    lines.append("bytes_by_tool: %s" % ", ".join("%s=%d" % kv for kv in tm["bytes_by_tool"].items()))
    lines.append("tool_results over %d B: %d (%s)" % (
        FAT_BYTES, tm["results_over_4096"]["total"],
        ", ".join("%s=%d" % kv for kv in tm["results_over_4096"]["by_tool"].items())))
    lines.append("fattest results:")
    for r in tm["fattest_results"]:
        lines.append("  %9d B  %-8s %s" % (r["bytes"], r["tool"], r["label"]))
    return lines


def report(root, transcript, breakdown=False):
    pm = project_metrics(root)
    tm = transcript_metrics(transcript, breakdown=breakdown) if transcript else None
    guard = pm["guard"]
    if tm is not None and tm["guard_stderr"] and guard.startswith("ON (logging enabled"):
        guard += "; blocks visible in transcript stderr=%d" % tm["guard_stderr"]
    lines = ["# harness metrics: %s" % root,
             "observer: verify=%s guard=%s   (OFF = no measurement happened here, not: nothing went wrong)"
             % (pm["verify"], guard),
             "  verify: %s" % pm["verify_note"]]
    if tm is not None:
        lines += [
            "transcript: %s  records=%d parse_errors=%d" % (tm["transcript"], tm["records"], tm["parse_errors"]),
            "tool_calls=%d  tool_result_count=%d  tool_result_bytes=%d" % (
                tm["tool_calls"], tm["tool_result_count"], tm["tool_result_bytes"]),
            "tool_calls_by_name: %s" % ", ".join("%s=%d" % kv for kv in tm["tool_calls_by_name"].items()),
            "is_error=%d (%.1f%% of tool_results)  can't_open_file=%d" % (tm["is_error"], tm["is_error_share"], tm["cant_open"]),
            "duplicate_reads=%d of %d Read calls (%d unique targets)" % (
                tm["duplicate_reads"], tm["read_calls"], tm["unique_read_targets"]),
            "read_path_repeats=%d  overlap_lines=%d  re_read_bytes_est=%d  "
            "post_compact_read_repeats=%d  allow_large_reads=%d  read_cap_hits=%d" % (
                tm["read_path_repeats"], tm["read_overlap_lines"], tm["re_read_bytes_est"],
                tm["post_compact_read_repeats"], tm["allow_large_reads"], tm["read_cap_hits"]),
            "compactions=%d  post_compact_15m_share=%.1f%% (%d of %d calls after the first compaction)" % (
                tm["compactions"], tm["post_compact_15m_share"], tm["post_compact_15m_calls"],
                tm["calls_after_first_compaction"]),
            "calls_per_life_between_compacts=%s" % tm["calls_per_life_between_compacts"],
            "tool_results over %d B=%d%s" % (
                FAT_BYTES, tm["results_over_4096"]["total"],
                "  by_tool: %s" % ", ".join("%s=%d" % kv for kv in tm["results_over_4096"]["by_tool"].items())
                if breakdown else "  (--breakdown adds the by-tool split and the fattest list)"),
        ]
        if breakdown:
            lines.append("-- breakdown (errors / bytes) --")
            lines += breakdown_lines(tm)
    else:
        lines.append("transcript: not given (transcript counters skipped)")
    lines += [
        "gate_records=%d  results=%s" % (pm["gate_records"], pm["gate_results"]),
        "blocks=%d  gave_up=%d  kind_results=%s" % (pm["blocks"], pm["gave_up"], pm["gate_kind_results"]),
    ]
    if pm["verify"] == "OFF" or pm["gate_records"] == 0:
        # An absent/never-run oracle and a clean oracle both print blocks=0: the report must not let
        # the reader confuse them.
        lines.append("oracle: OFF/never ran (verify=%s gate_records=%d) — blocks=0 here is the ABSENCE of a gate, "
                     "not a measured clean run" % (pm["verify"], pm["gate_records"]))
    lines += [
        "verify_fail_records=%d of %d stops logged in stop_payload" % (
            pm["verify_fail_records"], pm["stop_payload_records"]),
        "stop_payload_records=%d  decisions=%s" % (pm["stop_payload_records"], pm["stop_decisions"]),
        "stop_detector_reasons=%s" % pm["stop_detector_reasons"],
        "guard_interventions=%d  actions=%s  reasons=%s" % (
            pm["guard_interventions"], pm["guard_actions"], pm["guard_reasons"]),
        "gate_errors=%d  stopfailure_records=%d%s" % (
            pm["gate_errors"], pm["stopfailure_records"],
            "  [legacy: stopfail.py removed 14.12]" if pm.get("stopfailure_legacy") else ""),
        "state: session_keys=%s open_fails=%s open_det_fails=%s" % (
            pm.get("state_session_keys", "-"), pm.get("state_open_fails", "-"), pm.get("state_open_det_fails", "-")),
    ]
    if "verify_secs" in pm:
        lines.append("verify_secs: %s" % pm["verify_secs"])
    return lines, pm


def main():
    ap = argparse.ArgumentParser(description="read-only harness metrics")
    ap.add_argument("--project", required=True, help="project root (where .harness/ lives)")
    ap.add_argument("--transcript", help="session transcript JSONL")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--breakdown", action="store_true",
                    help="add error categories and bytes-by-tool for one transcript")
    args = ap.parse_args()
    root = os.path.abspath(args.project)
    if not os.path.isdir(root):
        print("metrics: no such project dir: %s" % root, file=sys.stderr)
        return 2
    if args.transcript and not os.path.isfile(args.transcript):
        print("metrics: no such transcript: %s" % args.transcript, file=sys.stderr)
        return 2
    if args.json:
        out = {"project": project_metrics(root)}
        if args.transcript:
            out["transcript"] = transcript_metrics(args.transcript, breakdown=args.breakdown)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    for line in report(root, args.transcript, breakdown=args.breakdown)[0]:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
