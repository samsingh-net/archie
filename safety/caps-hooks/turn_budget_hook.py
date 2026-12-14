"""Turn budget for Claude Code (UserPromptSubmit and PostToolUse events). Optional: nothing runs it until the owner adds it to a settings file.

    python turn_budget_hook.py <state-folder> [--budget N] --allow <folder> [--allow <folder> ...]     (the hook JSON arrives on stdin)

Purpose: a session that runs on without end after one prompt gets told to stop and report.

- UserPromptSubmit: resets the session's counter to 0.
- PostToolUse: adds 1 to it. When the count reaches the budget (default 150 tool calls since the last user prompt) the hook returns
  additional context for the model (`hookSpecificOutput.additionalContext`) with a fixed text; it says it once at the budget and once more at
  twice the budget. In between, and after that, it says nothing.
- It NEVER denies or blocks a tool call. A hard stop in the middle of an edit can leave files half written, so the hook only asks the model
  to stop; the model may still ignore the request.
- Tool calls made inside a subagent (the hook JSON carries `agent_id`) are not counted and never get the message.
- State: one small JSON file per session in `<state-folder>`, named `tb-<first 24 hex of sha256(session id)>.json` (the session id itself is
  not written). `tb-*.json` files older than 7 days (and `tb-*.tmp` leftovers older than a day) are removed by the hook (only those).
- Folder rules: a session counts only when its `cwd` is inside one of the `--allow` folders (no `--allow` = nothing happens), and never when
  the `cwd` has a `Private` part (any letter case), even inside an allowed folder.
- Standard library only. It never raises and always exits 0. Bad or empty input: no output. A corrupt state file counts as 0.
"""
import hashlib
import json
import os
import re
import sys
import time

DEFAULT_BUDGET = 150
MAX_AGE_S = 7 * 24 * 3600
TMP_AGE_S = 24 * 3600                        # a leftover tb-*.tmp (a hook killed between write and rename) is removed after a day
TEXT = ("Turn budget reached ({n} tool calls since the last prompt). Stop here: write what is done, what is not, "
        "and what you would do next, then wait.")


def parse_args(argv):
    """(state folder or None, budget, [allow folders])."""
    state, budget, allow, i = None, DEFAULT_BUDGET, [], 0
    while i < len(argv):
        a = argv[i]
        if a == "--allow" and i + 1 < len(argv):
            allow.append(argv[i + 1])
            i += 2
        elif a == "--budget" and i + 1 < len(argv):
            try:
                n = int(argv[i + 1])
                if n > 0:
                    budget = n
            except ValueError:
                pass
            i += 2
        elif a.startswith("--"):
            i += 1
        else:
            if state is None:
                state = a
            i += 1
    return state, budget, allow


def _parts(p):
    return [x.rstrip(" .").lower() for x in re.split(r"[\\/]+", str(p)) if x]


def _real(p):
    return os.path.normcase(os.path.realpath(str(p)))


def _inside(path, folder):
    """True when `path` is `folder` or inside it (real paths, case-folded; compared by whole path parts, so a folder called Claude2 is not inside one called Claude)."""
    try:
        return os.path.commonpath([path, folder]) == folder
    except ValueError:                                  # different drives, or one path is relative
        return False


def cwd_ok(cwd, allow):
    """True when `cwd` is inside an --allow folder and has no Private part (checked on the given path and on its real path)."""
    if not isinstance(cwd, str) or not cwd.strip():
        return False
    try:
        real = _real(cwd)
    except (OSError, ValueError):
        return False
    if "private" in _parts(cwd) or "private" in _parts(real):
        return False
    for a in allow:
        try:
            if a.strip() and _inside(real, _real(a)):
                return True
        except (OSError, ValueError):
            continue
    return False


def state_file(folder, session_id):
    return os.path.join(folder, "tb-" + hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:24] + ".json")


def read_count(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            n = json.load(f)["n"]
        return n if isinstance(n, int) and not isinstance(n, bool) and n >= 0 else 0
    except Exception:
        return 0


def write_count(path, n):
    tmp = f"{path}.{os.getpid()}.tmp"                    # one temp name per process: parallel hooks never share one
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"n": n}, f)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def clean_old(folder, now):
    try:
        for name in os.listdir(folder):
            if name.startswith("tb-") and (name.endswith(".json") or name.endswith(".tmp")):
                p = os.path.join(folder, name)
                try:
                    if os.path.isfile(p) and now - os.path.getmtime(p) > (MAX_AGE_S if name.endswith(".json") else TMP_AGE_S):
                        os.remove(p)
                except OSError:
                    pass
    except OSError:
        pass


def handle(payload, state, budget, allow, now=None):
    """The JSON object to print, or None. Writes the counter file."""
    if not state or not allow or not isinstance(payload, dict):
        return None
    ev, sid = payload.get("hook_event_name"), payload.get("session_id")
    if ev not in ("UserPromptSubmit", "PostToolUse") or not isinstance(sid, str) or not sid:
        return None
    if payload.get("agent_id"):                         # the docs: agent_id is present when the hook fires inside a subagent (or teammate)
        return None                                     # (agent_type alone is NOT used: it is also set for a main session run with --agent)
    if not cwd_ok(payload.get("cwd"), allow):
        return None
    os.makedirs(state, exist_ok=True)
    clean_old(state, time.time() if now is None else now)
    path = state_file(state, sid)
    if ev == "UserPromptSubmit":
        write_count(path, 0)
        return None
    n = read_count(path) + 1
    write_count(path, n)
    if n == budget or n == 2 * budget:
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": TEXT.format(n=n)}}
    return None


def main(argv=None, stdin=None, stdout=None):
    try:
        argv = sys.argv[1:] if argv is None else argv
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        try:
            payload = json.loads(stdin.read())
        except Exception:
            return 0
        state, budget, allow = parse_args(argv)
        out = handle(payload, state, budget, allow)
        if out:
            stdout.write(json.dumps(out) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
