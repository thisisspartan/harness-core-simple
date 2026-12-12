#!/usr/bin/env python3
"""Read-only stop-diagnosis: classify every stop event in the window, using only .harness/state logs and the
transcript. Never writes anything, always exits 0. One event = one stop_payload / stopfailure / gate_errors line.
Event classes: F detector_crashed (gate_errors within 60 s of the event), A api_error (stopfailure),
C detector_miss (decision=null + lead-in tail or empty text), B blocked (decision set;
gave_up_after_3_blocks when a GAVE_UP in gate.jsonl is within 60 s), D otherwise. CLASS line = the event nearest
--around (freshest without it); no events at all -> E."""
import argparse
import calendar
import glob
import json
import os
import subprocess
import sys
import time

FILES = ("stop_payload.jsonl", "gate.jsonl", "gate_errors.jsonl", "stopfailure.jsonl")
EVENT_FILES = (("stop_payload.jsonl", "payload"), ("gate_errors.jsonl", "gate_error"),
               ("stopfailure.jsonl", "failure"))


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


def parse_utc(v):
    """Transcript timestamps are UTC ISO (…T…:…:…Z); anything else is treated as local."""
    if not isinstance(v, str):
        return None
    try:
        if v.endswith("Z"):
            return calendar.timegm(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
        return time.mktime(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
    except (ValueError, OverflowError):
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


def event_tail(rec, kind):
    if kind == "failure":
        p = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        return p.get("error") or p.get("hook_event_name") or ""
    if kind == "gate_error":
        return rec.get("error") or rec.get("msg") or ""
    return rec.get("seen_tail") or ""


def classify_event(kind, rec, ts, errors_win, gate_win):
    for e in errors_win:
        ets = parse_ts(e.get("ts"))
        if ets is not None and abs(ets - ts) <= 60:
            return "F", "детектор упал; исключение записано в gate_errors.jsonl"
    if kind == "failure":
        return "A", "ход закончился ошибкой API (StopFailure), гейт её не блокирует"
    seen = (rec.get("seen_tail") or "").rstrip()
    if rec.get("decision") is None and (seen.endswith((":", "...", "…")) or rec.get("last_assistant_message_len") == 0):
        return "C", "детектор не среагировал на подводку/пустой ход (промах детектора)"
    if rec.get("decision"):
        for g in gate_win:
            if g.get("result") == "GAVE_UP":
                gts = parse_ts(g.get("ts"))
                if gts is not None and abs(gts - ts) <= 60:
                    return "gave_up_after_3_blocks", "гейт 3 раза блокировал и сдался", g
        return "B", "гейт блокировал остановку (штатная защита)"
    if rec.get("decision") is None and not isinstance(rec.get("seen_tail"), str):
        return "D", "запись есть, но формат без полей детектора (старая версия gate)"
    return "D", "ход закончился законченным текстом — причины остановки в логах нет"


def transcript_entries(session_id):
    if not session_id or not isinstance(session_id, str):
        return None, []
    pats = glob.glob(os.path.join(os.path.expanduser("~"), ".claude", "projects", "*", session_id + ".jsonl"))
    if not pats:
        return None, []
    path = max(pats, key=os.path.getmtime)
    entries = []
    try:
        with open(path, "rb") as f:
            for ln in f.read().splitlines():
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    entries.append(e)
    except OSError:
        return path, []
    rows = []
    for n, e in enumerate(entries, 1):
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content")
        if isinstance(content, str):
            kinds = ["text"]
            text = content
        elif isinstance(content, list):
            kinds = [b.get("type", "?") for b in content if isinstance(b, dict)]
            text = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
        else:
            kinds, text = [], ""
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        rows.append({"type": e.get("type"), "timestamp": e.get("timestamp"), "_epoch": parse_utc(e.get("timestamp")),
                     "message_id": msg.get("id"), "isApiErrorMessage": bool(e.get("isApiErrorMessage")),
                     "content_kinds": kinds, "text_head": text[:200] if e.get("isApiErrorMessage") else None,
                     "stop_reason": msg.get("stop_reason"), "output_tokens": usage.get("output_tokens"),
                     "text_len": len(text), "text_tail": text[-80:], "line": n})
    return path, rows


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
    events = []
    for name, kind in EVENT_FILES:
        for r in recs[name]:
            ts = parse_ts(r.get("ts"))
            if ts is None:
                continue
            res = classify_event(kind, r, ts, recs["gate_errors.jsonl"], recs["gate.jsonl"])
            ev = {"kind": kind, "ts": ts, "class": res[0], "why": res[1], "rec": r}
            if len(res) > 2:
                ev["gave_up_rec"] = res[2]
            events.append(ev)
    events.sort(key=lambda e: e["ts"])
    if not a.around:
        chosen = max(events, key=lambda e: e["ts"]) if events else None
    else:
        chosen = min(events, key=lambda e: abs(e["ts"] - center)) if events else None
    code, why = (chosen["class"], chosen["why"]) if chosen else \
        ("E", "ни stop_payload, ни stopfailure в окне нет: сессия, вероятно, запущена без плагина (до коммита 7da8eff)")

    sess = None
    for e in reversed(events):
        sid = e["rec"].get("session_id")
        if not sid and e["kind"] == "failure" and isinstance(e["rec"].get("payload"), dict):
            sid = e["rec"]["payload"].get("session_id")
        if sid:
            sess = sid
            break
    tpath, trows = transcript_entries(sess)
    if chosen and trows:
        withts = [r for r in trows if r["_epoch"] is not None]
        if withts:
            near = min(withts, key=lambda r: abs(r["_epoch"] - chosen["ts"]))
            shown = sorted(withts, key=lambda r: abs(r["_epoch"] - chosen["ts"]))[:6]
            shown.sort(key=lambda r: r["_epoch"])
        else:
            near, shown = None, trows[-6:]
    else:
        near, shown = None, trows[-4:]

    task_status = None
    tp = os.path.join(a.project, ".harness", "task.md")
    if code == "D" and os.path.isfile(tp):
        try:
            for line in open(tp, encoding="utf-8", errors="replace"):
                if line.lower().startswith(("status:", "- status:")):
                    task_status = line.strip()
        except OSError:
            pass

    procs = plugin_processes()
    if a.json:
        print(json.dumps({"window": [lo, hi], "processes": procs, "events": events,
                          "chosen": chosen, "transcript": tpath, "transcript_rows": trows,
                          "task_status": task_status, "class": code, "why": why},
                         ensure_ascii=False, indent=1))
    else:
        print("== 1. процессы claude (только с --plugin-dir) ==")
        for line in procs:
            print(("[PLUGIN] " if "--plugin-dir" in line else "[no plugin] ") + line[:200])
        print("== 2. события в окне %d мин: %d ==" % (a.window, len(events)))
        for e in events:
            tail = event_tail(e["rec"], e["kind"])
            print("   %s %s %-24s %r%s" % (time.strftime("%H:%M:%S", time.localtime(e["ts"])), e["kind"][:4],
                                           e["class"], tail[:60], " <-- CLASS" if e is chosen else ""))
        print("== 3. транскрипт сессии (%s), %s =="
              % (tpath or "не найден по session_id",
                 ("6 ближайших к выбранному событию" if chosen else "последние 4")))
        for r in shown:
            print("   %s type=%s ts=%s mid=%s api_err=%s kinds=%s%s"
                  % ("<--" if r is near else "   ", r["type"], r["timestamp"], r["message_id"],
                     r["isApiErrorMessage"], r["content_kinds"],
                     (" text=%r" % r["text_head"]) if r["text_head"] else ""))
            if near is not None and (r is near or (r["type"] == "assistant" and r["message_id"]
                                                   and r["message_id"] == near["message_id"])):
                print("       stop_reason=%s out_tok=%s kinds=%s text_len=%s%s line=%s"
                      % (r["stop_reason"], r["output_tokens"], r["content_kinds"], r["text_len"],
                         (" text_tail=%r" % r["text_tail"]) if r["text_len"] else "", r["line"]))
        if task_status:
            print("== task.md: %s" % task_status)
        print("CLASS: %s - %s" % (code, why))
        if chosen:
            print("строки лога выбранного события (%s):" % chosen["kind"])
            print("   " + json.dumps(chosen["rec"], ensure_ascii=False))
            if "gave_up_rec" in chosen:
                print("   " + json.dumps(chosen["gave_up_rec"], ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        print("stopdiag error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
        sys.exit(0)
