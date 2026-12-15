#!/usr/bin/env python3
"""Read-only harness metrics: one report per project, from a session transcript + .harness/state/*.jsonl.

Nothing is written, nothing is executed: this script only reads files and counts.
  python3 v1/scripts/metrics.py --project /path/to/project [--transcript /path/to/session.jsonl] [--json]

Every number is labelled with where it came from, and an absent observer is reported as an absent
observer: `observer: verify=OFF guard=OFF` means "no measurement happened here", NOT "nothing wrong
happened". A transcript and a state dir are two different epochs and are never merged.

Counters:
  tool_calls / tool_result_bytes / is_error / cant_open / duplicate_reads / compactions /
  post_compact_15m_share   <- transcript
  verify, guard, blocks, gave_up, verify_secs, stop_payload decisions <- .harness/state
"""
import argparse
import collections
import datetime
import json
import os
import sys

READ_TOOLS = ("Read",)
ORIENT_TOOLS = ("Read", "Bash", "Glob", "Grep")
CANT_OPEN = "can't open file"
WINDOW_SECS = 900  # 15 minutes after a compaction: the re-orientation window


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


def transcript_metrics(path):
    """One pass over a session transcript. No file is modified."""
    m = {"transcript": path}
    records = bad = 0
    tools = collections.Counter()
    read_keys = collections.Counter()
    result_count = result_bytes = errors = cant_open = 0
    tool_ts = []          # (dt, tool_name) for the post-compact window
    compacts = []         # dt of every compaction marker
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
                name = b.get("name") or "?"
                tools[name] += 1
                if dt:
                    tool_ts.append((dt, name))
                if name in READ_TOOLS:
                    read_keys[json.dumps(b.get("input"), sort_keys=True, ensure_ascii=False)] += 1
            elif b.get("type") == "tool_result":
                result_count += 1
                text = block_text(b.get("content"))
                result_bytes += len(text.encode("utf-8", "replace"))
                if b.get("is_error"):
                    errors += 1
                if CANT_OPEN in text:
                    cant_open += 1
    total_tools = sum(tools.values())
    dup_reads = sum(c - 1 for c in read_keys.values() if c > 1)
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
        "compactions": len(compacts),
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
        m["guard"] = "ON (logging enabled, never fired)"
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
            m["state_open_fails"] = len(st.get("fails") or {})
        except (OSError, ValueError):
            m["state_parse_error"] = True
    return m


def report(root, transcript):
    pm = project_metrics(root)
    lines = ["# harness metrics: %s" % root,
             "observer: verify=%s guard=%s   (OFF = no measurement happened here, not: nothing went wrong)"
             % (pm["verify"], pm["guard"]),
             "  verify: %s" % pm["verify_note"]]
    if transcript:
        tm = transcript_metrics(transcript)
        lines += [
            "transcript: %s  records=%d parse_errors=%d" % (tm["transcript"], tm["records"], tm["parse_errors"]),
            "tool_calls=%d  tool_result_count=%d  tool_result_bytes=%d" % (
                tm["tool_calls"], tm["tool_result_count"], tm["tool_result_bytes"]),
            "tool_calls_by_name: %s" % ", ".join("%s=%d" % kv for kv in tm["tool_calls_by_name"].items()),
            "is_error=%d (%.1f%% of tool_results)  can't_open_file=%d" % (tm["is_error"], tm["is_error_share"], tm["cant_open"]),
            "duplicate_reads=%d of %d Read calls (%d unique targets)" % (
                tm["duplicate_reads"], tm["read_calls"], tm["unique_read_targets"]),
            "compactions=%d  post_compact_15m_share=%.1f%% (%d of %d calls after the first compaction)" % (
                tm["compactions"], tm["post_compact_15m_share"], tm["post_compact_15m_calls"],
                tm["calls_after_first_compaction"]),
            "calls_per_life_between_compacts=%s" % tm["calls_per_life_between_compacts"],
        ]
    else:
        lines.append("transcript: not given (transcript counters skipped)")
    lines += [
        "gate_records=%d  results=%s" % (pm["gate_records"], pm["gate_results"]),
        "blocks=%d  gave_up=%d  kind_results=%s" % (pm["blocks"], pm["gave_up"], pm["gate_kind_results"]),
        "verify_fail_records=%d of %d stops logged in stop_payload" % (
            pm["verify_fail_records"], pm["stop_payload_records"]),
        "stop_payload_records=%d  decisions=%s" % (pm["stop_payload_records"], pm["stop_decisions"]),
        "stop_detector_reasons=%s" % pm["stop_detector_reasons"],
        "guard_interventions=%d  actions=%s  reasons=%s" % (
            pm["guard_interventions"], pm["guard_actions"], pm["guard_reasons"]),
        "gate_errors=%d  stopfailure_records=%d%s" % (
            pm["gate_errors"], pm["stopfailure_records"],
            "  [legacy: stopfail.py removed 14.12]" if pm.get("stopfailure_legacy") else ""),
        "state: session_keys=%s open_fails=%s" % (pm.get("state_session_keys", "-"), pm.get("state_open_fails", "-")),
    ]
    if "verify_secs" in pm:
        lines.append("verify_secs: %s" % pm["verify_secs"])
    return lines, pm


def main():
    ap = argparse.ArgumentParser(description="read-only harness metrics")
    ap.add_argument("--project", required=True, help="project root (where .harness/ lives)")
    ap.add_argument("--transcript", help="session transcript JSONL")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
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
            out["transcript"] = transcript_metrics(args.transcript)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return 0
    for line in report(root, args.transcript)[0]:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
