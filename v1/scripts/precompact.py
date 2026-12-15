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
RECENT_MAX = 15
INSPECT_TOOLS = ("Read", "Edit", "Write")
SEARCH_TOOLS = ("Grep", "Glob")  # Bash never appears here: a command line is not a fact worth keeping
TAIL_SIGNAL_BYTES = 512 << 10    # the tail a signal is read from: much less than TAIL_CAP, signals sit late
SEARCH_MAX = 5
ERROR_MAX = 2
SIG_CHARS = 160
TAIL_CAP = 2 << 20   # how far back we are willing to read at all: a 70 MB transcript stays on disk
CHUNK = 256 << 10    # read in chunks from the end and stop as soon as RECENT_MAX unique paths are in

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from lib import project_root
except Exception:  # noqa: BLE001 - fail open: fall back to the old rule
    def project_root(payload):
        return payload.get("cwd") or os.getcwd()


def inspect_entries(blob):
    """`Tool path` for every Read/Edit/Write tool_use in this block, in file order."""
    found = []
    for raw in blob.splitlines():
        if b'"tool_use"' not in raw:  # prefilter on bytes: a fat tool_result never reaches json.loads
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        blocks = content if isinstance(content, list) else []
        for b in blocks:
            if not isinstance(b, dict) or b.get("type") != "tool_use" or b.get("name") not in INSPECT_TOOLS:
                continue
            inp = b.get("input")
            path = inp.get("file_path") if isinstance(inp, dict) else None
            if isinstance(path, str) and path.strip():
                found.append("%s %s" % (b["name"], path.strip()))
    return found


def recent_lines(transcript_path):
    """Up to RECENT_MAX most recent unique paths the session opened with Read/Edit/Write.

    The summarizer keeps intent but loses coordinates; after a compact the model re-reads the
    same files it had already inspected (measured 15.12 by scripts/metrics.py: 48.5% of the calls
    after the first compaction in self-aware, 42.3% in infer-mon). Newest first.

    The tail is read in CHUNK steps from the end and the walk stops as soon as RECENT_MAX unique
    paths are found (never past TAIL_CAP). Measured 15.12 on real transcripts: at the moment of a
    compaction the 15 newest inspected paths sit 1.2-8.7 MB back in infer-mon (median 4.3 MB) and
    0.5-3.1 MB in self-aware (median 2.2 MB) - big tool_results crowd them out, so a fixed 256 KB
    tail found 15/15 paths 0 times out of 70 compactions. The chunk walk is what makes the block
    reach further without reading the whole file. Fail open: any problem returns []."""
    try:
        size = os.path.getsize(transcript_path)
    except OSError:
        return []
    out, seen = [], set()
    try:
        with open(transcript_path, "rb") as f:
            pos, read_bytes, carry = size, 0, b""
            while pos > 0 and read_bytes < TAIL_CAP and len(out) < RECENT_MAX:
                step = min(CHUNK, pos, TAIL_CAP - read_bytes)
                pos -= step
                f.seek(pos)
                # carry = the head of the line the previous (newer) chunk cut in half: it belongs here
                blob = f.read(step) + carry
                read_bytes += step
                if pos == 0:
                    parsed, carry = blob, b""
                else:
                    nl = blob.find(b"\n")
                    if nl == -1:            # the whole chunk sits inside one line: nothing to parse yet
                        carry = blob
                        if len(carry) > TAIL_CAP:
                            break
                        continue
                    parsed, carry = blob[nl + 1:], blob[:nl + 1]
                for entry in reversed(inspect_entries(parsed)):
                    path = entry.split(" ", 1)[1]
                    if path in seen:
                        continue
                    seen.add(path)
                    out.append(entry)
                    if len(out) == RECENT_MAX:
                        break
    except OSError:
        return []
    return out


def _one_line(text, limit):
    """First non-empty line of a tool_result, flattened and cut — the reason, not the whole error."""
    for line in str(text).splitlines():
        s = " ".join(line.split())
        if s:
            return s[:limit] + ("…" if len(s) > limit else "")
    return ""


def tail_signals(transcript_path):
    """What the session was last searching for and what last failed, newest first.

    The summarizer drops both: after a compact the model re-runs a Grep it had already run, or repeats
    a command that just errored. Only Grep/Glob tool_use lines and is_error tool_result lines are read —
    never a Bash command line, and never a successful result body. Read from a fixed 512 KiB tail
    (signals sit at the very end, so this needs none of the chunk walk that recent_lines needs).
    Fail open: any problem returns []."""
    try:
        size = os.path.getsize(transcript_path)
        with open(transcript_path, "rb") as f:
            step = min(size, TAIL_SIGNAL_BYTES)
            f.seek(size - step)
            blob = f.read(step)
    except OSError:
        return []
    out, seen_search = [], set()
    n_search = n_error = 0
    for raw in reversed(blob.splitlines()):
        if b'"tool_use"' not in raw and b'"tool_result"' not in raw:
            continue
        try:
            rec = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            continue
        msg = rec.get("message") if isinstance(rec, dict) else None
        content = msg.get("content") if isinstance(msg, dict) else None
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "tool_use" and b.get("name") in SEARCH_TOOLS and n_search < SEARCH_MAX:
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                what = str(inp.get("pattern") or inp.get("regex") or "").strip()
                where = str(inp.get("path") or "").strip()
                if not what or what in seen_search:
                    continue
                seen_search.add(what)
                n_search += 1
                out.append("%s %s%s" % (b["name"], what[:80], (" (in %s)" % where) if where else ""))
            elif b.get("type") == "tool_result" and b.get("is_error") is True and n_error < ERROR_MAX:
                body = b.get("content")
                if isinstance(body, list):
                    body = " ".join(str(x.get("text", "")) if isinstance(x, dict) else str(x) for x in body)
                line = _one_line(body, SIG_CHARS)
                if line:
                    n_error += 1
                    out.append("FAILED: %s" % line)
        if n_search >= SEARCH_MAX and n_error >= ERROR_MAX:
            break
    return out


def fit_recent(base, lines, cap):
    """Append the block only as far as the output cap allows; whole lines only."""
    if not lines:
        return base
    header = "--- recently inspected (newest first, from the transcript tail) ---"
    body = base + "\n\n" + header
    used, kept = len(body), []
    for i, line in enumerate(lines):
        reserve = 30 if i < len(lines) - 1 else 0  # room for the "[N more omitted]" notice
        if used + 1 + len(line) + reserve > cap:
            break                                  # whole lines only: a cut path is worse than none
        kept.append(line)
        used += 1 + len(line)
    if not kept:
        return base  # no room for even one path: a bare header would be a lie about the block
    omitted = len(lines) - len(kept)
    if omitted and used + 1 + len("[N more omitted]") <= cap:
        kept.append("[%d more omitted]" % omitted)
    return body + "\n" + "\n".join(kept)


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
    try:
        # what actually changed, in file names: the summarizer otherwise loses which files were touched
        p = subprocess.run(["git", "-C", root, "diff", "HEAD", "--stat", "--", ".", ":(exclude).harness"],
                           capture_output=True, text=True, timeout=5)
        if p.returncode == 0 and p.stdout.strip():
            diff = p.stdout.strip()
            parts.append("--- git diff --stat ---\n" + diff[:500]
                         + ("\n[…diff truncated]" if len(diff) > 500 else ""))
    except Exception:  # noqa: BLE001
        pass
    text = "\n\n".join(parts)
    transcript = d.get("transcript_path")
    if isinstance(transcript, str) and transcript:
        try:
            sig = tail_signals(transcript)
            if sig:
                text += "\n\n--- last searches and failures (newest first, from the transcript tail) ---\n" \
                        + "\n".join(sig)
            text = fit_recent(text, recent_lines(transcript), OUT_CAP)  # inspected block stays last
        except Exception:  # noqa: BLE001 - the block is a bonus, never a reason to break the brief
            pass
    print(text[:OUT_CAP])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - a broken pre-compact brief must never break the session
        print("harness precompact error: %s" % e, file=sys.stderr)
    sys.exit(0)
