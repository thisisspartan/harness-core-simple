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


def main():
    try:
        d = json.load(sys.stdin)
        if not isinstance(d, dict):
            d = {}
    except Exception:
        d = {}
    root = d.get("cwd") or os.getcwd()

    parts = ["PreCompact briefing (harness): сохрани в саммари — цель задачи, статус, "
             "последние доказанные факты (выводы команд), следующие шаги. Не выдумывай детали, "
             "которых нет ниже; не сваливай всё в один абзац."]
    task = os.path.join(root, ".harness", "task.md")
    if os.path.isfile(task):
        try:
            txt = open(task, encoding="utf-8", errors="replace").read()
            parts.append("--- .harness/task.md ---\n" + txt[:2500])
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
