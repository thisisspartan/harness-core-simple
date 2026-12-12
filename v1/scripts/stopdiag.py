#!/usr/bin/env python3
"""Read-only stop-diagnosis: classify why the agent stopped, using only .harness/state logs and the transcript.
Never writes anything, always exits 0. Classes: F detector_crashed, A api_error, C detector_miss, B blocked,
D normal_stop, E no_hook_event (checked in that order)."""
import argparse
import glob
import json
import os
import subprocess
import sys
import time

FILES = ("stop_payload.jsonl", "gate.jsonl", "gate_errors.jsonl", "stopfailure.jsonl")


def parse_ts(v):
    """gate.py/lib.log use epoch floats; gate.py payload logs and stopfail.py use ISO local %Y-%m-%dT%H:%M:%S%z."""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return time.mktime(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
        except (ValueError, OverflowError):
            return None
    return None


def read_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for ln in f:
                try:
                    d = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    out.append(d)
    except OSError:
        pass
    return out


def in_window(rec, lo, hi):
    ts = parse_ts(rec.get("ts"))
    return ts is not None and lo <= ts <= hi


def plugin_processes():
    try:
        r = subprocess.run(["ps", "-eo", "pid,lstart,args"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in r.stdout.splitlines():
        if "claude" in line and "ps -eo" not in line:
            rows.append(line.strip())
    return rows


def transcript_tail(session_id, n=4):
    if not session_id or not isinstance(session_id, str):
        return None, []
    pats = glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", session_id + ".jsonl"))
    if not pats:
        return None, []
    path = max(pats, key=os.path.getmtime)
    entries = []
    try:
        with open(path, "rb") as f:
            for ln in f.read().splitlines()[-40:]:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    entries.append(e)
    except OSError:
        return path, []
    rows = []
    for e in entries[-n:]:
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            kinds = ["text"]
            first = content[:200]
        elif isinstance(content, list):
            kinds = [b.get("type", "?") for b in content if isinstance(b, dict)]
            first = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")[:200]
        else:
            kinds, first = [], ""
        rows.append({"type": e.get("type"), "timestamp": e.get("timestamp"), "message_id": msg.get("id"),
                     "isApiErrorMessage": bool(e.get("isApiErrorMessage")), "content_kinds": kinds,
                     "text_head": first if e.get("isApiErrorMessage") else None})
    return path, rows


def classify(state, payload_win, gate_win, errors_win, failures_win):
    if errors_win:
        return "F", "детектор упал; исключение записано в gate_errors.jsonl", errors_win[-1:]
    if failures_win:
        return "A", "ход закончился ошибкой API (StopFailure), гейт её не блокирует", failures_win[-1:]
    for p in payload_win:
        seen = (p.get("seen_tail") or "").rstrip()
        if p.get("decision") is None and (seen.endswith((":", "...", "…")) or p.get("last_assistant_message_len") == 0):
            return "C", "детектор не среагировал на подводку/пустой ход (промах детектора)", [p]
    for p in payload_win:
        if p.get("decision"):
            for g in gate_win:
                if g.get("result") == "GAVE_UP":
                    return "gave_up_after_3_blocks", "гейт 3 раза блокировал и сдался", [p, g]
            return "B", "гейт блокировал остановку (штатная защита)", [p]
    for p in payload_win:
        if p.get("decision") is None and isinstance(p.get("seen_tail"), str):
            return "D", "ход закончился законченным текстом — причины остановки в логах нет", [p]
    if payload_win:
        return "D", "запись есть, но формат без полей детектора (старая версия gate)", payload_win[-1:]
    return "E", "ни stop_payload, ни stopfailure в окне нет: сессия, вероятно, запущена без плагина (до коммита 7da8eff)", []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=os.getcwd())
    ap.add_argument("--around", help="local HH:MM of the stop (default: now)")
    ap.add_argument("--window", type=int, default=15, help="minutes around --around")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    state = os.path.join(a.project, ".harness", "state")
    if a.around:
        hh, mm = a.around.split(":")
        center = time.mktime(time.strptime(time.strftime("%Y-%m-%d") + " %02d:%02d" % (int(hh), int(mm)),
                                           "%Y-%m-%d %H:%M"))
    else:
        center = time.time()
    lo, hi = center - a.window * 60, center + a.window * 60

    recs = {name: [r for r in read_jsonl(os.path.join(state, name)) if in_window(r, lo, hi)] for name in FILES}
    payload_win = recs["stop_payload.jsonl"]
    procs = plugin_processes()
    sess = None
    for p in reversed(payload_win):
        if p.get("session_id"):
            sess = p["session_id"]
            break
    tpath, trows = transcript_tail(sess)
    code, why, basis = classify(state, payload_win, recs["gate.jsonl"], recs["gate_errors.jsonl"],
                                recs["stopfailure.jsonl"])

    task_status = None
    tp = os.path.join(a.project, ".harness", "task.md")
    if code == "D" and os.path.isfile(tp):
        try:
            for line in open(tp, encoding="utf-8", errors="replace"):
                if line.lower().startswith(("status:", "- status:")):
                    task_status = line.strip()
        except OSError:
            pass

    if a.json:
        print(json.dumps({"window": [lo, hi], "processes": procs, "records": recs, "transcript": tpath,
                          "transcript_tail": trows, "task_status": task_status, "class": code, "why": why},
                         ensure_ascii=False, indent=1))
    else:
        print("== 1. процессы claude (только с --plugin-dir) ==")
        for line in procs:
            print(("[PLUGIN] " if "--plugin-dir" in line else "[no plugin] ") + line[:200])
        print("== 2. записи в окне %d мин ==" % a.window)
        for name in FILES:
            print("-- %s: %d" % (name, len(recs[name])))
            for r in recs[name]:
                if name == "stop_payload.jsonl":
                    print("   ts=%s src=%s lam_len=%s seen_tail=%r transcript_tail=%r decision=%s"
                          % (r.get("ts"), r.get("src"), r.get("last_assistant_message_len"), r.get("seen_tail"),
                             r.get("transcript_tail"), r.get("decision")))
                else:
                    print("   " + json.dumps(r, ensure_ascii=False)[:200])
        print("== 3. транскрипт сессии (%s), последние 4 ==" % (tpath or "не найден по session_id"))
        for r in trows:
            print("   type=%s ts=%s mid=%s api_err=%s kinds=%s%s"
                  % (r["type"], r["timestamp"], r["message_id"], r["isApiErrorMessage"], r["content_kinds"],
                     (" text=%r" % r["text_head"]) if r["text_head"] else ""))
        if task_status:
            print("== task.md: %s" % task_status)
        print("CLASS: %s - %s" % (code, why))
        print("основано на:")
        for b in basis:
            print("   " + json.dumps(b, ensure_ascii=False)[:300])
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print("stopdiag error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        sys.exit(0)
