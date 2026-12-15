#!/usr/bin/env python3
"""PreCompact hook: prints a plain-text briefing (<=4000 chars, no hookSpecificOutput) so the summarizer
keeps the harness state. stdout only — nothing is written to disk (start.py reads task.md directly).
Always exit 0 (fail open)."""
import json
import os
import subprocess
import sys

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

OUT_CAP = 4000
TASK_CAP = 2500

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from lib import project_root
except Exception:  # noqa: BLE001 - fail open: fall back to the old rule
    def project_root(payload):
        return payload.get("cwd") or os.getcwd()


def main():
    try:
        d = json.load(sys.stdin)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    root = project_root(d)

    parts = ["PreCompact briefing (harness): сохрани в саммари — цель задачи, статус, "
             "последние доказанные факты (выводы команд), следующие шаги. Не выдумывай детали, "
             "которых нет ниже; не сваливай всё в один абзац."]
    task = os.path.join(root, ".harness", "task.md")
    if os.path.isfile(task):
        try:
            txt = open(task, encoding="utf-8", errors="replace").read()
            cut = len(txt) - TASK_CAP
            parts.append("--- .harness/task.md ---\n" + txt[:TASK_CAP]
                         + ("\n[truncated: %d chars omitted; Read .harness/task.md]" % cut if cut > 0 else ""))
        except OSError:
            pass
    try:
        # plain --short: untracked dirs stay collapsed (dir/ not a per-file flood) — the brief must not balloon
        p = subprocess.run(["git", "-C", root, "status", "--short"],
                           capture_output=True, text=True, timeout=5)
        if p.returncode == 0 and p.stdout.strip():
            parts.append("--- git status --short ---\n" + p.stdout.strip()[:800])
    except Exception:
        pass
    print("\n\n".join(parts)[:OUT_CAP])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - a broken pre-compact brief must never break the session
        print("harness precompact error: %s" % e, file=sys.stderr)
    sys.exit(0)
