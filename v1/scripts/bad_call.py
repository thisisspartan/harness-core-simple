#!/usr/bin/env python3
"""PostToolBatch guard: counts consecutive batches that contain rejected tool calls
(<tool_use_error> — wrong tool/InputValidationError, failed Edit, plus the anchored unwrapped
permission-deny line) and nudges the model back
to native tools — a bare phrase in ordinary tool output never counts, so Read-ing this file is safe.
- HINT_AT (2): inject additionalContext with native names and corrected schema keys.
- STOP_AT (6): block the loop before the next model call (stderr becomes the reason).
Clean batches of only {Read, Glob, Grep} PRESERVE the streak (Edit(bad)->Read->Edit(bad) keeps
protecting); any other clean batch (including Bash) resets it. HARNESS_GATE=0 -> exit 0. Always fail open."""
import json
import os
import re
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

HINT_AT = 2
STOP_AT = 6
KEEP_SEARCH_TOOLS = {"Read", "Glob", "Grep"}
TOOL_ERROR_RE = re.compile(r"<tool_use_error>(.*?)</tool_use_error>", re.DOTALL)
REJECT_RE = re.compile(r"InputValidationError|Error: No such tool(?: available)?|"
                       r"Permission (?:to use .+ has been|for this .+ was) denied")
# measured 14.12 (probe_final1, 2.1.311): a settings permission deny arrives UNWRAPPED in
# PostToolBatch tool_response ("Permission to use Bash with command ... has been denied."),
# with no <tool_use_error> tag — anchored match so numbered Read output cannot match.
DENY_RE = re.compile(r"^\s*Permission (?:to use .+ has been|for this .+ was) denied")
# measured low-bit session (14.12): a failed Edit is the most common rejected call and arrives tagged;
# anchored so that an ordinary Read/Edit output naming the same phrases does not count.
EDIT_RE = re.compile(r"^\s*(?:String to replace not found|Found \d+ matches of the string to replace|"
                     r"File has not been read yet)")

HINT_MSG = ("Harness hint: подряд идущие вызовы инструментов отклоняются (see <tool_use_error> above). "
            "Вызывай только инструменты, объявленные в этой сессии, с точными ключами схем: "
            "Read/Edit/Write: file_path; Bash: command (Grep/Glob — только если объявлены, иначе "
            "grep -rn / find через Bash); не создавай алиасов-обёрток. "
            "Перед Edit перечитай участок через Read(file_path, offset, limit) и сузь old_string до "
            "3–5 уникальных строк с точными отступами (целиком через Write переписывай только небольшой файл).")
STOP_MSG = ("Harness guard stopped the loop: %d rejected tool batches in a row (last errors above). "
            "Не повторяй тот же вызов: перечитай контекст (Read), используй уже полученный вывод "
            "и нативные инструменты (Read/Edit/Write/Bash/Glob/Grep) с точными ключами, либо спроси оператора.")


def resp_text(r):
    """Serialize a PostToolBatch tool_response (string | content-block list | dict) into text."""
    if isinstance(r, str):
        return r
    if isinstance(r, list):
        return "\n".join(resp_text(x) for x in r)
    if isinstance(r, dict):
        for k in ("text", "content"):
            v = r.get(k)
            if v is not None:
                return resp_text(v)
        return json.dumps(r, ensure_ascii=False)
    return "" if r is None else str(r)


def is_rejected(tool_response):
    """REJECT_RE or EDIT_RE inside <tool_use_error> blocks, plus DENY_RE anchored at the very start of
    the response (the unwrapped permission-deny shape). Bare phrases elsewhere never count."""
    text = resp_text(tool_response)
    for inner in TOOL_ERROR_RE.findall(text):
        if REJECT_RE.search(inner) or EDIT_RE.match(inner):
            return True
    return bool(DENY_RE.match(text))


def state_path(session_id, agent_id):
    sid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(session_id or "nosess"))
    aid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(agent_id or "main"))
    return os.path.join(tempfile.gettempdir(), "claude-bad-call", f"{sid}__{aid}.json")


def load_streak(path):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f).get("streak")
        return v if isinstance(v, int) and v >= 0 else 0
    except (OSError, ValueError):
        return 0


def save_streak(path, n):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"streak": n}, f)
        os.replace(tmp, path)
    except OSError:
        pass


def main():
    if os.environ.get("HARNESS_GATE") == "0":
        return
    try:
        d = json.load(sys.stdin)
        calls = d.get("tool_calls")
        if not isinstance(calls, list) or not calls:
            return
    except Exception:
        return

    bad = sum(1 for c in calls if isinstance(c, dict) and is_rejected(c.get("tool_response")))
    path = state_path(d.get("session_id"), d.get("agent_id"))
    streak = load_streak(path)
    if bad:
        streak += 1
    elif all(isinstance(c, dict) and (c.get("tool_name") or "") in KEEP_SEARCH_TOOLS for c in calls):
        pass  # pure Read/Glob/Grep interlude: preserve the streak
    else:
        streak = 0  # any other clean work (incl. Bash/Edit success) proves the model moved on
    save_streak(path, streak)

    if streak >= STOP_AT:
        # measured 14.12 (probe A, 2.1.311): PostToolBatch exit 2 stops the whole -p loop
        # (result.terminal_reason=hook_stopped, no next turn). Clear the state so the guard does not
        # re-trigger for the next run in the same session.
        try:
            os.remove(path)
        except OSError:
            pass
        sys.stderr.write(STOP_MSG % streak + "\n")
        sys.exit(2)
    if streak >= HINT_AT:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolBatch", "additionalContext": HINT_MSG}}))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001 - a broken guard must never break the session
        print("harness bad_call error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
    sys.exit(0)
