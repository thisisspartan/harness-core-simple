#!/usr/bin/env python3
"""StopFailure diagnostic sink: append the whole payload (+ts) to .harness/state/stopfailure.jsonl.
Never blocks, never prints, always exit 0 — even on garbage or empty stdin."""
import json
import os
import sys
import time

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8")


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except Exception:
        payload = None
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from lib import project_root, rotate_tail
        root = project_root(payload if isinstance(payload, dict) else {})
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
        if payload is None:
            rec["raw"] = raw
        else:
            rec["payload"] = payload
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "stopfailure.jsonl")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        rotate_tail(p)
    except Exception as e:  # noqa: BLE001
        print("stopfail log error: %s" % e, file=sys.stderr)
    sys.exit(0)


if __name__ == "__main__":
    main()
