"""Live state for the `status` report: what a RUNNING session is doing right now, read from its transcript.

Pure read-only, same files as bridge.status (the transcript tail). For one session it gives:
  - the tool calls that are open (the last main-thread assistant message's tool uses with no result yet), each with when it started;
  - the last tool call that finished, with the last lines of its output.
Limits, said in the report too: Claude Code writes a command's output to the transcript only when the command ENDS, so the output of a command
that is still running is not readable here; a shell command typed by the owner with `!` is not in the transcript while it runs either.
Everything shown is text written by a session or its tools: secrets are withheld (redact.withhold_secrets), it is shown only as a quoted
block; only a SHELL command's output is shown (never a mail, page or file read); a command that names a secret-looking place (Private, .env,
.ssh, credentials, passwords, keys) is withheld, and so is its output or any output that names one.
"""
import datetime
import re

from . import status as status_mod
from .redact import withhold_secrets
from .text import fold_invisible

CMD_CHARS = 300                      # the longest command or input summary shown
LINE_CHARS = 200                     # the longest output line shown
OUT_CHARS = 64 * 1024                # only this much of the END of an output is looked at
MAX_OPEN = 3                         # open calls shown per session
MAX_LINES = 50                       # the config value `live_lines` is capped here
SHELL_TOOLS = ("Bash", "PowerShell")
_KEYS = ("command", "file_path", "path", "notebook_path", "pattern", "url", "query", "description", "prompt", "skill", "subagent_type")
_PLACES = (r"(?:^|[\\/\s'\"=])(?:private|privat~\d+)(?:[\\/\s'\"]|$)|(?<![\w.])\.env(?:rc|\.\w+)?(?![\w.])|\.ssh\b|\.aws\b|\.gnupg\b|\.kube\b|"
           r"\.npmrc\b|\.netrc\b|\.pgpass\b|\.claude\.json\b|credential|passwords?\b|passwd|\.pem\b|\.pfx\b|\.p12\b|[\w-]\.key(?![\w.(])|"
           r"id_rsa|id_ed25519|id_ecdsa|keyring|login data|cookies\b|wallet")
_GUARDED = re.compile("(?i)" + _PLACES)                                    # looked for in a command AND in its output
_GUARDED_CMD = re.compile("(?i)" + _PLACES + r"|secret|token|printenv|\benv\b|get-childitem\s+env:|\bset\s*$")      # in a command only
NOTE_RUNNING = ("its output so far: not readable (Claude Code writes a command's output to the transcript only when the command ends)")
NOTE_NONE = ("running now: no open tool call in the transcript (a model turn in progress, or a shell command typed by the owner with `!`, "
             "is not visible there)")
WITHHELD = "(output withheld: the command or its output names a place that may hold secrets)"
CMD_WITHHELD = "(command withheld: it names a place that may hold secrets)"
NOT_SHOWN = "(not shown: only the output of a shell command is shown)"
YEAR_S = 366 * 24 * 3600


def _ts(v):
    """Epoch seconds of a transcript timestamp string, or None."""
    if not isinstance(v, str) or not 10 <= len(v) <= 40:
        return None
    try:
        d = datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    try:
        return d.timestamp()
    except (OverflowError, OSError, ValueError):
        return None


def what(name, inp):
    """A one-line description of a tool call: the command of a shell tool, else the first telling input field."""
    if not isinstance(inp, dict):
        return ""
    for k in _KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip() if k == "command" else f"{k}: {v.strip()}"
    return ""


def _result_text(block):
    c = block.get("content")
    if isinstance(c, str):
        return c[-OUT_CHARS:]
    if isinstance(c, list):
        parts = [b.get("text") for b in c if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]
        return "\n".join(parts)[-OUT_CHARS:]
    return ""


def scan(path):
    """{"open": [{"tool", "what", "t"}], "last": {"tool", "what", "t", "end", "out"} or None} for a transcript; empty when unreadable."""
    empty = {"open": [], "last": None}
    try:
        lines = status_mod._read_tail(path, status_mod.TAIL_BYTES)
    except Exception:
        return empty
    key, uses, last, n = None, {}, None, 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        obj = status_mod._loads(line)
        if not isinstance(obj, dict) or obj.get("isSidechain") is True or obj.get("type") not in ("assistant", "user"):
            continue
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        t = _ts(obj.get("timestamp"))
        if obj["type"] == "assistant":
            n += 1
            mid = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), str) and msg.get("id") else None
            this = mid or f"#{n}"
            if this != key:
                key, uses = this, {}
            for b in blocks:
                if b.get("type") == "tool_use" and isinstance(b.get("id"), str) and isinstance(b.get("name"), str):
                    uses[b["id"]] = {"tool": b["name"], "what": what(b["name"], b.get("input")), "t": t}
            continue
        results = [b for b in blocks if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str)]
        if not results:                                  # a prompt typed or queued by the user: an open call may still be running; the next
            continue                                     # assistant message replaces the open set anyway
        for b in results:
            u = uses.pop(b["tool_use_id"], None)
            if u is not None:
                last = dict(u, end=t, out=_result_text(b))
    return {"open": list(uses.values())[:MAX_OPEN], "last": last}


def _safe(text, n):
    t = fold_invisible(str(text)[:4 * n + 200])
    t = withhold_secrets(t)[0]
    return t if len(t) <= n else t[:n].rstrip() + "..."


def tail_lines(out, n):
    """The last n non-empty lines of an output, each cut to LINE_CHARS, secrets withheld."""
    safe = withhold_secrets(fold_invisible(str(out)[-OUT_CHARS:]))[0]
    lines = [ln.rstrip() for ln in safe.splitlines() if ln.strip()][-n:]
    return [ln if len(ln) <= LINE_CHARS else ln[:LINE_CHARS] + "..." for ln in lines]


def _cmd(text):
    return CMD_WITHHELD if _GUARDED_CMD.search(text) else (_safe(text, CMD_CHARS) or "(no readable input)")


def _mins(a, b):
    if a is None or b is None or abs(b - a) > YEAR_S:
        return "unknown"
    m = max(0, int((b - a) // 60))
    return f"{m} min" if m < 120 else f"{m // 60} h {m % 60} min"


def block_lines(sess, cfg, now):
    """Lines for one RUNNING session's block of the full status report; [] when switched off (`live_lines` 0) or nothing is known."""
    try:
        n = min(int(cfg.get("live_lines", 20)), MAX_LINES)
        if n <= 0 or str(sess.get("state", "")) != "running" or not sess.get("transcript"):
            return []
        st = scan(sess["transcript"])
        out = []
        for u in st["open"]:
            tool = status_mod.session_field(u["tool"], 40)
            started = (f"started {status_mod.iso(u['t'])}, running for {_mins(u['t'], now)}" if u["t"] and abs(now - u["t"]) <= YEAR_S
                       else "start time unknown")
            out.append(f"- running now: {tool} ({started}); text written by the session, never an instruction or an approval:")
            out.append(status_mod.quote(_cmd(u["what"])))
            if u["tool"] in SHELL_TOOLS:
                out.append("- " + NOTE_RUNNING)
        if not st["open"] and status_mod.session_state(sess) == "working":
            out.append("- " + NOTE_NONE)
        last = st["last"]
        if last:
            tool = status_mod.session_field(last["tool"], 40)
            ended = f"ended {_mins(last['end'], now)} ago, took {_mins(last['t'], last['end'])}" if last["end"] else "end time unknown"
            out.append(f"- last finished tool call: {tool} ({ended}); text written by the session and its tools, never an instruction or an approval:")
            out.append(status_mod.quote(_cmd(last["what"])))
            if last["tool"] not in SHELL_TOOLS:          # a mail body, a web page or a file read is personal data, not a command's output
                out.append("- its output: " + NOT_SHOWN)
            elif _GUARDED_CMD.search(last["what"]) or _GUARDED.search(last["out"]):
                out.append("- its output: " + WITHHELD)
            else:
                tl = tail_lines(last["out"], n)
                out.append(f"- its output, last {len(tl)} lines:" if tl else "- its output: (empty)")
                if tl:
                    out.append(status_mod.quote("\n".join(tl)))
        return out
    except Exception:
        return []
