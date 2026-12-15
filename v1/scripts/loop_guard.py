#!/usr/bin/env python3
"""PreToolUse loop guard: blocks 8 identical calls, 3 cycles of length 2..4 in a row, a no-op Edit,
and a bare `cat`/unbounded `head`/`tail` of a file over 4096 B (bash_cat: the whole file lands in context).

Two-stage response (measured low-bit session, 14.12): the 1st and 2nd hit only block the call
(stderr + exit 2 / permissionDecision deny); the 3rd consecutive block stops the loop outright
(`continue: False`) and clears the guard state so the next run in the session starts clean.
HARNESS_GATE=0 -> the guard never intervenes. State is isolated per (session_id, agent_id).
Every blocked call is logged to .harness/state/guard.jsonl in projects that have .harness/.
"""
import fcntl, hashlib, json, os, re, shlex, sys, tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import log_guard, loop_same_n, project_root  # noqa: E402

if hasattr(sys.stdin, "reconfigure"):
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")

SAME_N = loop_same_n()  # a non-numeric env must not kill the hook (fail-open to the default)
PAIR_CYCLES = 3  # A,B,A,B,A,B — and the same for periods 3 and 4
PERIODS = (2, 3, 4)
CAP = max(SAME_N, PAIR_CYCLES * max(PERIODS))  # history long enough for either window
STOP_BLOCKS = 3  # 3 consecutive blocked calls = the model is ignoring the guard

try:
    d = json.load(sys.stdin)
    if os.environ.get("HARNESS_GATE") == "0":
        sys.exit(0)  # baseline measurement: the guard must not intervene
    name = d.get("tool_name") or ""
    inp = d.get("tool_input") or {}
    if name == "Bash":
        payload = (inp.get("command") or "").strip() if isinstance(inp, dict) else ""
        if not payload:
            sys.exit(0)
    else:
        payload = json.dumps(inp, sort_keys=True, ensure_ascii=False)
    h = hashlib.sha256((name + "\0" + payload).encode("utf-8")).hexdigest()
    sid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(d.get("session_id") or "nosess"))
    aid = re.sub(r"[^a-zA-Z0-9_-]", "_", str(d.get("agent_id") or "main"))
except Exception:
    sys.exit(0)

dir_ = os.path.join(tempfile.gettempdir(), "claude-loop-guard")
path = os.path.join(dir_, f"{sid}__{aid}.json")
blocks_path = os.path.join(dir_, f"{sid}__{aid}.blocks.json")

# D2 (16.12): load_history -> save_json is a read-modify-write; parallel agents (subagents, concurrent
# tool calls) lost updates (measured: 40 parallel calls -> 9/12 entries). One exclusive flock per agent
# serializes the whole check; the fd lives until exit, so every later read sees the committed state.
try:
    os.makedirs(dir_, exist_ok=True)
    _lock_fd = open(os.path.join(dir_, f"{sid}__{aid}.lock"), "w")
    fcntl.flock(_lock_fd, fcntl.LOCK_EX)
except OSError:
    _lock_fd = None  # fail open: no lock, the guard still works single-threaded as before


def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def load_history():
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        return old[-CAP:] if isinstance(old, list) else []
    except (OSError, ValueError):
        return []


def bump_blocks(key):
    """Consecutive blocked calls of this agent, whatever the kind of loop (cycle, identical calls, no-op Edit):
    one counter per agent. Only an allowed call resets it (see the os.remove at the bottom). `key` is stored
    for diagnostics only — keying the counter let a model alternate two loop kinds and never reach STOP_BLOCKS."""
    prev = 0
    try:
        with open(blocks_path, encoding="utf-8") as f:
            old = json.load(f)
        if isinstance(old, dict):
            prev = int(old.get("count", 0))
    except (OSError, ValueError):
        pass
    return prev + 1


def just_blocked():
    """The hash the guard blocked last time, or None. Retrying exactly that call is a block too:
    the model ignored the guard even though the cycle pattern itself no longer matches."""
    try:
        with open(blocks_path, encoding="utf-8") as f:
            old = json.load(f)
        if isinstance(old, dict) and int(old.get("count", 0)) > 0:
            return old.get("last_blocked")
    except (OSError, ValueError):
        pass
    return None


def save_json(target, obj):
    try:
        os.makedirs(dir_, exist_ok=True)
        tmp = f"{target}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f)
        os.replace(tmp, target)
    except OSError:
        pass


def clear_state():
    for p in (path, blocks_path):
        try:
            os.remove(p)
        except OSError:
            pass


FAT_FILE = 4096      # same threshold metrics.py uses for a tool_result that is big enough to hurt
HEAD_TAIL_MAX = 150  # a bounded tail of a fat file is what start.py tells the model to do


def _subcommands(cmd):
    out = []
    for part in re.split(r"&&|\|\|", cmd):
        out.extend(s for s in part.split(";") if s.strip())
    return out


def detect_bash_cat(cmd, root):
    """A bare `cat` of a big file — or an unbounded head/tail of one — dumps the whole file into context.
    Only subcommands whose output actually reaches the model are judged: a redirect (>), a pipe (|) or a
    heredoc (<<) sends it elsewhere, and that is the measured blind zone (262 of 324 Bash calls use them).
    Returns a reason string, or None to allow."""
    for sub in _subcommands(cmd):
        if "<<" in sub or "|" in sub or ">" in sub:
            continue
        try:
            toks = shlex.split(sub)
        except ValueError:
            continue
        prog = toks[0] if toks else ""
        if prog not in ("cat", "head", "tail"):
            continue
        n, args = None, []
        it = iter(toks[1:])
        for t in it:
            if t in ("-n", "--lines"):
                try:
                    n = int(next(it))
                except (StopIteration, ValueError):
                    n = None
            elif t.startswith("-n") and t[2:].isdigit():
                n = int(t[2:])
            elif t.startswith("-"):
                continue
            else:
                args.append(t)
        if prog in ("head", "tail") and (n is None or n <= HEAD_TAIL_MAX):
            continue  # head/tail default to 10 lines: bounded output is the point of the tool
        for a in args:
            if any(c in a for c in "$*?~`{"):
                continue  # not a plain path: shell expansion could resolve to anything
            path = a if os.path.isabs(a) else os.path.join(root, a)
            if os.path.isdir(path):
                continue  # a directory's size is not a file's size
            try:
                size = os.path.getsize(path)
            except OSError:
                continue  # a missing path is not a context blow-up
            if size > FAT_FILE:
                shown = "%s %s" % (prog, a) if prog == "cat" else "%s -n %s %s" % (prog, n, a)
                return "%s reads %d B of one file into context" % (shown, size)
    return None


# a no-op Edit can never change the file: it is denied, but it is counted too — a model that repeats
# the same old_string == new_string three times is in a loop, exactly like an identical-call loop.
if (name == "Edit" and isinstance(inp, dict)
        and isinstance(inp.get("old_string"), str) and isinstance(inp.get("new_string"), str)
        and inp["old_string"] == inp["new_string"]):
    reason = ("Edit с old_string == new_string ничего не меняет; "
              "перечитай файл через Read(file_path, offset, limit) и повтори с реальным old_string.")
    n = bump_blocks("noop")  # one counter: no-op Edits on different files are the same loop
    log_guard(d, "loop_guard", "stop" if n >= STOP_BLOCKS else "deny", "noop_edit")
    if n >= STOP_BLOCKS:
        clear_state()
        out = deny(reason)
        out["continue"] = False
        out["stopReason"] = f"loop guard stopped: {STOP_BLOCKS} consecutive no-op Edit calls ignored"
        print(json.dumps(out))
    else:
        keep = just_blocked()  # keep the last blocked hash: the 'repeat of the call just blocked' check survives
        save_json(blocks_path, {"key": "noop", "count": n, **({"last_blocked": keep} if keep else {})})
        print(json.dumps(deny(reason)))
    sys.exit(0)

if name == "Bash":
    why = detect_bash_cat(payload, project_root(d))
    if why:
        reason = (f"{why}. Не читай файл целиком через Bash: перечитай его через "
                  "Read(file_path, offset, limit), либо redirected вывод уже на диске — покажи tail -n 60.")
        n = bump_blocks("bash_cat")  # one counter per agent, like every other loop kind
        log_guard(d, "loop_guard", "stop" if n >= STOP_BLOCKS else "deny", "bash_cat")
        if n >= STOP_BLOCKS:
            clear_state()
            out = deny(f"Loop guard stopped the session: {why} in a row, {n} blocked calls in a row.")
            out["continue"] = False
            out["stopReason"] = f"loop guard stopped: {STOP_BLOCKS} consecutive blocked calls ({why})"
            print(json.dumps(out))
        else:
            # same two stages as the cycle loop: stderr + exit 2 keeps the reason in the tool error
            save_json(blocks_path, {"key": "bash_cat", "count": n, "last_blocked": h})
            sys.stderr.write(
                f"Loop guard blocked Bash (bash_cat: {why}, block {n}/{STOP_BLOCKS}). "
                "Use Read(file_path, offset, limit) or `tail -n 60` of a file you already redirected.\n"
            )
            sys.exit(2)  # exit 2 is what blocks the call; exit 0 with stderr would only warn
        sys.exit(0)

hist = load_history()
cand = (hist + [h])[-CAP:]
same_loop = len(cand) >= SAME_N and len(set(cand[-SAME_N:])) == 1
period_loop, period = False, 0
for p in PERIODS:
    need = PAIR_CYCLES * p
    if len(cand) >= need and len(set(cand[-p:])) == p and cand[-need:] == cand[-p:] * PAIR_CYCLES:
        period_loop, period = True, p
        break

again = just_blocked() == h
if same_loop or period_loop or again:
    if same_loop:
        kind = f"{SAME_N} identical calls"
    elif period_loop:
        kind = f"{PAIR_CYCLES} cycles of length {period}"
    else:
        kind = "a repeat of the call just blocked"
    save_json(path, cand)  # a blocked retry belongs to the history: it keeps the cycle in phase
    n = bump_blocks("loop")  # one counter per agent: a period-2 and a period-3 loop are the same loop
    log_guard(d, "loop_guard", "stop" if n >= STOP_BLOCKS else "deny", kind)
    if n >= STOP_BLOCKS:
        clear_state()
        out = deny(f"Loop guard stopped the session: {kind} in a row, {n} blocked calls in a row.")
        out["continue"] = False
        out["stopReason"] = f"loop guard stopped: {kind} in a row ({n} consecutive blocked calls)"
        print(json.dumps(out))
        sys.exit(0)
    save_json(blocks_path, {"key": "loop", "count": n, "last_blocked": h})
    sys.stderr.write(
        f"Loop guard blocked {name} ({kind} in a row, block {n}/{STOP_BLOCKS}). "
        "Stop repeating: use the output you already got, change approach, or ask the operator.\n"
    )
    sys.exit(2)

save_json(path, cand)  # history is kept: identical calls must accumulate across allowed calls
try:
    os.remove(blocks_path)  # an allowed call proves the model moved on: the block count resets
except OSError:
    pass
sys.exit(0)
