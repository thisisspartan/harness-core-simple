#!/usr/bin/env python3
"""Stop hook with three guards, one per-session block counter PER KIND (verify: `fails`, detectors:
`det_fails`, each capped at MAX_BLOCKS):
1. truncated_leadin / empty_turn: the driver model ended a turn with a lead-in ("сейчас проверю:", "вот что…:")
   or with no visible text at all — read the last assistant turn from transcript_path (text blocks only).
2. task_incomplete: .harness/task.md says the task is still in progress (explicit active status, or unchecked
   `- [ ]` boxes when the Status is not done/waiting/"not started"; the git tree is NOT inspected).
   Waiting-for-operator status always passes; a done status passes only when its acceptance boxes are all
   checked (D3, 16.12) and never when an active word also matches («В РАБОТЕ, ждём оператора» blocks).
3. .harness/verify: unchanged legacy gate — runs on an unverified tree, blocks while it fails.
Detectors run ALWAYS (even on a clean/verified tree, even with no verify script or no git). Every read that
fails (no transcript, broken JSON) fails OPEN: a broken gate must never break the session."""
import json
import os
import re
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import file_sha1, load_state, log, project_root, rotate_tail, save_state, tree_id  # noqa: E402

for _stream in (sys.stdin, sys.stdout):  # Claude Code speaks UTF-8 on hook stdio, whatever the locale
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")
MAX_BLOCKS = 3
try:
    TIMEOUT = max(1, min(580, int(os.environ.get("HARNESS_VERIFY_TIMEOUT", "540"))))  # must stay below the hook timeout (600)
except ValueError:
    TIMEOUT = 540
TAIL_LINES = 40
TAIL_CHARS = 4000

# --- detector tunables (operator-facing thresholds live here) ---
TAIL_BYTES = 131072          # first read window of the transcript; grows x8 then whole file
GROW_FACTOR = 8
SHORT_TEXT_CHARS = 240       # a whole reply this short can still be a promise-only stall
LEADIN_ENDS = (":", "...", "…")
_RU_VERBS = (r"запущу|проверю|сделаю|посмотрю|прочитаю|напишу|исправлю|добавлю|выполню|начну|продолжу|попробую|"
             r"запускаю|проверяю|смотрю|читаю|пишу|исправляю|добавляю|выполняю|начинаю|продолжаю|перейду|займусь|"
             r"обновлю|создам|найду|разберу|соберу|прогоню|приступаю|приступлю|применю|починю|вызову|открою|сверю|посчитаю|"
             r"пришлю|сообщу|вышлю|вернусь")
_RU_FILLER = r"(?:отлично|хорошо|понял[а]?|ок|окей|итак|теперь|сейчас|дальше|далее|затем|потом|сначала|и)"
PROMISE_RE = re.compile(  # verb-based: «Сейчас всё работает» must NOT match, «Теперь проверю» must
    r"^\W*(?:" + _RU_FILLER + r"\W+){0,3}(?:(?:" + _RU_VERBS + r")\b|давай(?:те)?\b)"
    r"|^\W*(?:сейчас|теперь|дальше|далее|затем|потом|сначала)\W+(?:\w+\W+){0,2}(?:" + _RU_VERBS + r")\b"
    r"|^\W*(?:(?:ok|okay|alright|great|now|next|first|then|so)\W+){0,3}"
    r"(?:let me|let's|i'll|i will|i'm going to|i am going to|going to)\b",
    re.I | re.U)
DONE_RE = re.compile(r"(ВЫПОЛНЕНО|ЗАКРЫТ|\bDONE\b)", re.IGNORECASE)
ACTIVE_RE = re.compile(r"(В РАБОТЕ|В ПРОЦЕССЕ|IN PROGRESS|НЕ ВЫПОЛНЕНО|NOT DONE|НЕ ЗАКРЫТ)", re.IGNORECASE)
WAIT_RE = re.compile(r"(ОЖИДАН|WAITING|BLOCKED|ОПЕРАТОР)", re.IGNORECASE)
STATUS_RE = re.compile(r"(?im)^\s*(?:[-*]\s*)?(?:Status|Phase):\s*(.*)$")
BOX_RE = re.compile(r"(?m)^\s*[-*] \[ \]")
NOT_STARTED_RE = re.compile(r"\bnot started\b", re.IGNORECASE)

# Layout-leak detector: raw tool markup that leaked into the visible reply (a driver model emitting
# pseudo-tool text instead of a real tool_use). Patterns are inline-structure-based on purpose:
# prose that merely mentions "<tool_call>" mid-sentence (no backticks) must NOT be blocked.
# `</?function_calls>` is anchored (line start) or requires a following <invoke — otherwise ordinary
# Russian prose that merely mentions the tag would be blocked (measured 14.12, T4 caveat).
# `<function=...>` is anchored the same way (line start, or a following <parameter / </function>):
# prose that merely mentions `<function=Read>` without backticks must not block the stop.
# `<=x>`, `<invoke ...name=` and `<parameter...>` are anchored the same way (line start, or a closing
# context: `<=x><`, `</invoke>`, `</parameter>` on the same line) — prose like «упомянут <parameter=cmd>
# без бэктиков» must not block. Deliberately NOT `[^>]*>\s*\S`: that would match «<parameter=cmd> без».
LEAK_RE = re.compile(r"(?m)(?:^[ \t]*</?tool_call>|<tool_call>\s*(?:</?[\w:=]|[\{\[])|(?:^[ \t]*</?function_calls>|<function_calls>\s*<invoke)"
                     r"|(?:^[ \t]*<function[=:]\s*[\w.\-]+>|<function[=:]\s*[\w.\-]+>\s*(?:<parameter|</function>))"
                     r"|(?:^[ \t]*<=[\w.\-]+>|<=[\w.\-]+>\s*<)"
                     r"|(?:^[ \t]*<invoke\b[^>]*\bname=|<invoke\b[^>]*\bname=[^>]*>[^\n]*</invoke>)"
                     r"|(?:^[ \t]*<parameter(?:=[\w.\-]+|\s+name=)"
                     r"|<parameter(?:=[\w.\-]+|\s+name=)[^>]*>[^\n]*</parameter>))")
CODE_RE = re.compile(r"```.*?```|~~~.*?~~~|`[^`\n]*`", re.DOTALL)

LEADIN_MSG = ("Ты оборвал ход на подводке без вызова инструмента. Вызови нужный инструмент прямо сейчас "
              "или дай законченный итог (не заканчивай на ':' / '...', не обещай «сейчас проверю» без результата).")
LEAK_MSG = ("В видимом ответе обнаружена сырая разметка вызова инструмента (псевдо-tool_use текстом). "
            "Инструменты вызываются только штатным механизмом: вызови настоящий инструмент либо дай итог без разметки.")
EMPTY_MSG = ("Последний ход не содержит видимого текста вообще. Либо вызови инструмент, либо дай полный ответ.")
TASK_MSG = ("Задача по .harness/task.md ещё активна. Либо доделай и закрой чекбоксы/поставь Status: ВЫПОЛНЕНО, "
            "либо явно зафиксируй Status: ОЖИДАНИЕ ОПЕРАТОРА (с вопросом оператору).")


def last_assistant_text(path):
    """Visible text (type=text blocks only) of the LAST assistant message, or None = cannot evaluate (fail open).
    "" means the turn had no visible text. Reads the tail 128KiB, then x8, then the whole file; the first line of
    a cut window is dropped, and a turn group starting at the window edge widens (it may be truncated).
    Sidechain and API-error turns are skipped; a turn with tool_use is not our business."""
    if not path or not isinstance(path, str):
        return None
    try:
        size = os.path.getsize(path)
        window = TAIL_BYTES
        while True:
            whole = window >= size
            with open(path, "rb") as f:
                f.seek(0 if whole else size - window)
                lines = f.read().split(b"\n")
            if not whole:
                lines = lines[1:]  # drop the partial line the seek cut
            entries = []
            for ln in lines:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    entries.append(e)
            asst = [i for i, e in enumerate(entries) if e.get("type") == "assistant" and not e.get("isSidechain")
                    and isinstance(e.get("message"), dict)]
            if asst:
                last = entries[asst[-1]]
                mid = last["message"].get("id")
                group = [i for i in asst if entries[i]["message"].get("id") == mid] if mid else [asst[-1]]
                if whole or group[0] > 0:  # group touching the window edge may be cut: widen
                    break
            else:
                if whole:
                    return None
                window *= GROW_FACTOR
                continue
            if whole:
                break
            window *= GROW_FACTOR
        if last.get("isApiErrorMessage"):
            return None
        parts = []
        for i in group:
            content = entries[i]["message"].get("content")
            if isinstance(content, str):
                parts.append(content)
                continue
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") in ("tool_use", "server_tool_use"):
                    return None
                if b.get("type") == "text" and isinstance(b.get("text"), str):
                    parts.append(b["text"])
        return "\n".join(parts)
    except Exception:
        return None


TAIL_PROMISE_RE = re.compile(r"\b(?:пришлю|сообщу|вышлю|вернусь|опишу|расскажу|отправлю|отчитаю)\b", re.I)


def leadin_reason(text, bg_open=False):
    if text is None:
        return None
    t = text.strip()
    if not t:
        return "empty_turn"
    last = t.splitlines()[-1].strip()
    if t.endswith(("```", "?")) or last.startswith("|") or last.endswith("|"):
        return None
    if t.endswith(LEADIN_ENDS):
        return "truncated_leadin"
    if len(t) <= SHORT_TEXT_CHARS and len(t.splitlines()) <= 2 and PROMISE_RE.search(t):
        return "truncated_leadin"
    if bg_open and len(t) <= SHORT_TEXT_CHARS and TAIL_PROMISE_RE.search(last) and not DONE_RE.search(t):
        # measured 14.12 (T4 rep3): an async subagent is still running and the reply closes with a
        # future promise («вердикт пришлю сразу») — that is a lead-in with a different verb, not a result
        return "truncated_leadin"
    return None


def leak_reason(text):
    """Raw tool markup in the visible reply -> reason. Fenced code is stripped first; a leak that only
    fills code fences (no prose at all) is still a leak — the turn produced nothing but pseudo-tool text."""
    if not text:
        return None
    outside = CODE_RE.sub("", text)
    if LEAK_RE.search(outside):
        return "layout_leak"
    if not outside.strip() and LEAK_RE.search(text):
        return "layout_leak"
    return None


def task_reason(root):
    """.harness/task.md completion state -> reason code or None."""
    p = os.path.join(root, ".harness", "task.md")
    if not os.path.isfile(p):
        return None
    try:
        txt = open(p, encoding="utf-8", errors="replace").read()
    except OSError:
        return None
    status = ""
    mm = STATUS_RE.findall(txt)
    if mm:
        status = mm[-1].strip()
    if not status:
        sec = re.search(r"(?im)^#{1,4}\s*Status\s*$", txt)
        if sec:
            for line in txt[sec.end():].splitlines():
                if line.strip():
                    status = line.strip().lstrip("-* ").strip()
                    break
    if status:
        # Order matters (D3, 16.12): ACTIVE first — «В РАБОТЕ, ждём оператора» is in progress, not waiting.
        if ACTIVE_RE.search(status):
            return "task_incomplete"
        if WAIT_RE.search(status):
            return None
        # DONE must anchor at the start of Status: 'partially done' is not done.
        # Strict rule (operator 16.12): an anchored DONE with unchecked boxes is not done either.
        if DONE_RE.match(status):
            return "task_incomplete" if BOX_RE.search(txt) else None
        if NOT_STARTED_RE.search(status):  # the parsed Status only: the template's `# legend:` line
            return None                    # also contains "not started" and must not mask open boxes
    if BOX_RE.search(txt):
        return "task_incomplete"
    return None


def run_verify(root, path):
    """-> (exit_code | None on timeout, last output lines). Output goes to a file, so a background process
    that inherited it cannot delay us. On timeout the whole process group is killed."""
    out = os.path.join(root, ".harness", "state", "verify.out")
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        p = subprocess.Popen([path], cwd=root, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT,
                             start_new_session=True)
        try:
            rc = p.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            rc = None
    with open(out, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 65536))
        data = f.read().decode("utf-8", "replace")
    tail = "\n".join(data.splitlines()[-TAIL_LINES:])
    if len(tail) > TAIL_CHARS:
        tail = "...[truncated]\n" + tail[-TAIL_CHARS:]
    return rc, tail


def log_payload(root, payload, src, txt, decision):
    """B1/E2 diagnostic: one line per invocation in .harness/state/stop_payload.jsonl. Never affects gate behavior."""
    try:
        lam = payload.get("last_assistant_message")
        if src == "transcript":
            tt = txt
        else:
            tt = last_assistant_text(payload.get("transcript_path"))
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
               "session_id": payload.get("session_id"),
               "hook_event_name": payload.get("hook_event_name"),
               "keys": sorted(payload),
               "has_last_assistant_message": isinstance(lam, str),
               "last_assistant_message_len": len(lam) if isinstance(lam, str) else None,
               "src": src,
               "seen_len": None if txt is None else len(txt),
               "seen_tail": None if txt is None else txt[-60:],
               "transcript_tail": None if tt is None else tt[-60:],
               "decision": decision}
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, "stop_payload.jsonl")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        rotate_tail(p)
    except Exception:
        pass


def log_gate_error(root, sess, e):
    """D1: detector-block exceptions must not be swallowed silently — one JSON line, then still fail open."""
    try:
        d = os.path.join(root, ".harness", "state")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "gate_errors.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "session": sess,
                                "error": type(e).__name__, "msg": str(e)[:300]}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def clear_fails(root, st, sess):
    """An allowed stop ends the 'in a row' streak in BOTH counters."""
    changed = False
    for bucket in ("fails", "det_fails"):
        if sess in st.get(bucket, {}):
            st[bucket].pop(sess, None)
            changed = True
    if changed:
        save_state(root, st)


def bump_fails(root, sess, st, extra_log, bucket="fails"):
    """Per-session, PER-KIND block counter (`fails` for verify, `det_fails` for the detectors),
    each capped at MAX_BLOCKS. -> attempt number, or None if the cap is reached (gave up, state saved).
    The two budgets are separate on purpose: two cosmetic lead-in blocks must not spend the verify
    gate's budget and switch the oracle off for the rest of the session.
    The `base` tree is recorded only for a verify give-up: it means 'this tree was checked and we stopped
    nagging about it'. A detector give-up must NOT write it — that would mark an unverified tree as settled
    and silently switch the verify gate off for the rest of the session."""
    fails = st.setdefault(bucket, {})
    res = extra_log.pop("res", "FAIL")  # a log label, not a field: keep it out of the GAVE_UP record too
    n = fails.get(sess, 0) + 1
    if n > MAX_BLOCKS:
        fails.pop(sess, None)
        if extra_log.get("kind") == "verify":
            st.setdefault("base", {})[sess] = tree_id(root) or "nogit"
            st.setdefault("base_verify", {})[sess] = file_sha1(os.path.join(root, ".harness", "verify"))
        log(root, dict(session=sess, result="GAVE_UP", attempt=n, **extra_log))
        save_state(root, st)
        return None
    fails[sess] = n
    log(root, dict(session=sess, result=res, attempt=n, **extra_log))
    save_state(root, st)
    return n


def main():
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return
    except Exception:
        return
    if os.environ.get("HARNESS_GATE") == "0":
        return
    root, sess = project_root(payload), payload.get("session_id") or "?"
    st = load_state(root)

    # --- guards 1+2: run ALWAYS, before any verify/tree early-exit ---
    reasons = []
    txt, src = None, "transcript"
    try:
        lam = payload.get("last_assistant_message")
        if isinstance(lam, str):  # E1: the payload text is fresher than the transcript file
            txt, src = lam, "payload"
        else:
            txt = last_assistant_text(payload.get("transcript_path"))
        bg = payload.get("background_tasks")
        bg_open = bool(bg) if isinstance(bg, list) else False
        r = leadin_reason(txt, bg_open=bg_open)
        if r:
            reasons.append(r)
        lr = leak_reason(txt)
        if lr:
            reasons.append(lr)
        tr = task_reason(root)
        if tr:
            reasons.append(tr)
    except Exception as e:  # noqa: BLE001 - a broken detector never breaks the session, but it is logged
        log_gate_error(root, sess, e)
    log_payload(root, payload, src, txt, "detector:%s" % ";".join(reasons) if reasons else None)
    det_msg = None
    if reasons:
        n = bump_fails(root, sess, st, {"kind": "detector", "reasons": reasons, "res": "BLOCK",
                                        "verify_exists": os.path.isfile(os.path.join(root, ".harness", "verify"))},
                       bucket="det_fails")
        if n is not None:
            msgs = {"truncated_leadin": LEADIN_MSG, "empty_turn": EMPTY_MSG, "task_incomplete": TASK_MSG,
                    "layout_leak": LEAK_MSG}
            print(json.dumps({"decision": "block", "reason": "; ".join(reasons) + " (attempt %d/%d). %s"
                              % (n, MAX_BLOCKS, " ".join(msgs[r] for r in reasons))}))
            return
        det_msg = "harness gate gave up: %s after %d blocks" % ("; ".join(reasons), MAX_BLOCKS)
        # fall through to guard 3: a detector give-up must not switch the verify oracle off for this stop

    def emit(msg=None):
        """Exactly one JSON object on stdout; with det_msg set, the give-up notice is merged, not appended."""
        parts = [p for p in (det_msg, msg) if p]
        if parts:
            print(json.dumps({"systemMessage": "; ".join(parts)}))

    # --- guard 3: verify gate (keyed by the tree AND the hash of .harness/verify itself) ---
    # Reached even after a detector give-up: the Oracle must not silently switch off for this stop.
    verify = os.path.join(root, ".harness", "verify")
    if not os.path.isfile(verify):
        clear_fails(root, st, sess)
        emit()
        return
    if not os.access(verify, os.X_OK):
        emit("harness gate off: .harness/verify is not executable (chmod +x)")
        return
    tree = tree_id(root)
    if tree is None:
        clear_fails(root, st, sess)
        emit()
        return
    vsha = file_sha1(verify)
    bv = st.get("base_verify", {})
    # tree_id() ignores .harness/, so a cached tree match is only trustworthy together with the hash of
    # the verify script that produced it: a verify created or edited mid-session must run again.
    # A state file written before these keys existed keeps the old behaviour (no key = no re-run).
    pass_hit = tree == st.get("pass") and ("pass_verify" not in st or st.get("pass_verify") == vsha)
    base_hit = tree == st.get("base", {}).get(sess) and (sess not in bv or bv.get(sess) == vsha)
    if pass_hit or base_hit:
        clear_fails(root, st, sess)
        emit()  # already verified by this exact script, or nothing changed in this session: do not re-run
        return
    t0 = time.time()
    rc, tail = run_verify(root, verify)
    secs = round(time.time() - t0, 1)
    fails = st.setdefault("fails", {})
    if rc == 0:
        st["pass"] = tree_id(root) or tree  # AFTER the run: verify may itself create files (build artifacts)
        st["pass_verify"] = vsha
        fails.pop(sess, None)
        st.get("det_fails", {}).pop(sess, None)  # a PASSing stop is an allowed stop: it ends both streaks
        log(root, {"session": sess, "result": "PASS", "secs": secs})
        save_state(root, st)
        if det_msg:
            emit("verify PASS: the tree is checked")  # the stop ends nagging: one JSON, merged
        return
    why = "timed out after %ds" % TIMEOUT if rc is None else "exited %d" % rc
    n = bump_fails(root, sess, st, {"kind": "verify", "rc": rc, "secs": secs})
    if n is not None:
        # only the block JSON on stdout: the detector GAVE_UP is already in gate.jsonl
        print(json.dumps({"decision": "block",
                          "reason": ".harness/verify %s (attempt %d/%d). Last %d lines:\n%s"
                                    % (why, n, MAX_BLOCKS, TAIL_LINES, tail)}))
    else:
        emit("harness gate gave up: .harness/verify still failing after %d attempts:\n%s" % (MAX_BLOCKS, tail))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # noqa: BLE001
        print("harness gate error: %s: %s" % (type(e).__name__, e), file=sys.stderr)
    sys.exit(0)
