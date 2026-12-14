"""Autopilot, version 1: DRY RUN ONLY.

While the flag logs/bridge-autopilot.json is on, the bridge looks at the running sessions about every 3 minutes and, for each one that opted
in and is idle, decides with FIXED rules (no model) between:
  nudge     the latest report names a next step: the bridge WOULD send the fixed sentence NUDGE_TEXT. Version 1 sends nothing: it only logs
            the line, so the owner can read two days of them before anything is ever sent.
  escalate  everything else that needs a person: a question, a choice, a permission prompt, "waiting on the owner", a /clear request, a report
            that bridge.sensitive flags, or a report with no next step. One row in the queue file `<results>/autopilot-queue.md`.
Nothing here sends, starts, answers or approves anything, and nothing here reads more than `status` already reads.

Opt in: a session is looked at only when its FIRST real user message (not a harness-injected one) holds a line `autopilot: on`.
Kill switch: `python -m bridge autopilot off`. Off is the default; the flag runs at most 12 hours and every start of the bridge turns it off.
Log: one line per decision in `<log>/autopilot-YYYY-MM-DD.md`; the same latest report of a session is decided once.
"""
import hashlib
import json
import math
import os
import re
import time
from pathlib import Path

from bridge.mailbox import inside, iso

from . import pending as pending_mod
from . import sensitive
from . import status as status_mod
from .redact import clean

FLAG = "bridge-autopilot.json"
STATE = "bridge-autopilot-state.json"
QUEUE_ID = "autopilot-queue"
DEFAULT_HOURS = 12.0
MAX_HOURS = 12.0
INTERVAL_S = 180                     # between two passes
IDLE_S = 180                         # a session must have been quiet this long
PER_HOUR = 3                         # nudges per session
PER_DAY = 10
MAX_FLAG_BYTES = 4096
MAX_STATE_BYTES = 256 * 1024
MAX_SESSIONS = 200                   # sessions remembered in the state file
QUEUE_ROWS = 20
NOTE_CHARS = 120
CLI_SETTER = "owner-cli"
NUDGE_TEXT = "Continue with the next step of your approved plan. This is an automatic nudge, not the owner's approval of anything new."
DRY_NOTE = "Autopilot version 1 is a dry run: it logs what it would send and sends nothing."
HOURS_TEXT = "hours must be a number above 0 and at most 12"
OPT_IN_RE = re.compile(r"(?im)^[ \t]*autopilot:[ \t]*on[ \t]*$")
NEXT_RE = re.compile(r"(?im)^[ \t]*(?:[-*][ \t]*)?(?:\*\*)?next step(?:\*\*)?[ \t]*:[ \t]*[A-Za-z]")     # never a quoted (`> `) line
WAITING_RE = re.compile(r"(?i)waiting\s+on\s+the owner|needs?\s+the\s+owner|your\s+(?:call|decision|yes)|approv|confirm|permission|go-ahead|go ahead|"
                        r"let me know|tell me|defer to you|may i\b|should i\b|shall i\b|do you\b|would you\b|which\b|whether\b|\boptions?\b|"
                        r"\bdecide|\bchoose|\bprefer|disagree")
# Work that changes something hard to undo or outside the project: a nudge never follows it, whatever bridge.sensitive says.
RISKY_RE = re.compile(r"(?i)\b(?:migrat|truncat|drop\b|chmod|chown|commit|merge|push|\bpr\b|pull request|deploy|release|restart|reboot|shut ?down|"
                      r"stop\b|kill|disabl|turn(?:ing)? off|switch(?:ing)? off|bypass|overrid|hook|setting|config|permission|credential|password|"
                      r"secret|token|key\b|wire\b|transfer|invoice|live\b|production|prod\b|database|rotate|revert|reset|force|rm\b|wipe|erase|"
                      r"uninstall|upgrade|update the bridge|session)")
QUESTION_MARKS = ("?", "？", "¿", "؟")
NUDGE_MAX_CHARS = 1200               # a longer report is read by a person
SKIP_PREFIXES = ("<system-reminder>", "<local-command-", "<command-name>", "<command-message>")
REMINDER_RE = re.compile(r"(?s)<system-reminder>.*?(?:</system-reminder>|\Z)")


# ------------------------------------------------------------------------------------------------------------------ the flag (kill switch)
def _logs(logs_dir=None):
    return Path(logs_dir) if logs_dir else Path(__file__).resolve().parent.parent / "logs"


def _num(v):
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def read_flag(logs_dir=None):
    """The flag dict when it is a well-formed ON flag, else None (also when unreadable)."""
    try:
        path = _logs(logs_dir) / FLAG
        if path.stat().st_size > MAX_FLAG_BYTES:
            return None
        d = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or d.get("on") is not True or not _num(d.get("until")) or not _num(d.get("set_at")):
            return None
        if not 0 < d["until"] - d["set_at"] <= MAX_HOURS * 3600 + 60:
            return None
        return d
    except Exception:
        return None


def is_on(now, logs_dir=None):
    d = read_flag(logs_dir)
    return bool(d) and now < d["until"] and d["set_at"] <= now + 60 and d["until"] - now <= MAX_HOURS * 3600 + 60


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_flag(on, hours, set_by, now, logs_dir=None):
    """Write the flag atomically. Returns the `until` epoch (0 for off). Raises OSError."""
    until = now + hours * 3600 if on else 0
    _write_json(_logs(logs_dir) / FLAG, {"on": bool(on), "until": until, "set_by": str(set_by)[:40], "set_at": now})
    return until


def off_at_start(logs_dir=None, now=None):
    """Called once when the bridge starts: a flag left on by an earlier run is switched off. Never raises."""
    try:
        if read_flag(logs_dir):
            write_flag(False, 0, "bridge-start", time.time() if now is None else now, logs_dir)
            return True
    except Exception:
        pass
    return False


# ------------------------------------------------------------------------------------------------------------------ the rules
def opted_in(transcript):
    """True when the session's FIRST user message (typed, or the bridge's start prompt) holds a line `autopilot: on`. Tool results and
    everything a session wrote itself never count."""
    try:
        lines = status_mod._read_head(transcript, status_mod.HEAD_BYTES)
    except Exception:
        return False
    for line in lines[:status_mod.ENTRY_LINES]:
        obj = status_mod._loads(line.strip()) if line.strip() else None
        if not isinstance(obj, dict) or obj.get("type") != "user" or obj.get("isSidechain") is True or obj.get("isMeta") is True:
            continue                                     # a meta entry is text the harness injected (rules, memory files), never the owner's prompt
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                continue
            content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
        if not isinstance(content, str) or not content.strip() or content.lstrip().startswith(SKIP_PREFIXES):
            continue
        return bool(OPT_IN_RE.search(REMINDER_RE.sub("", content[:20000])))      # injected reminder blocks inside the prompt never count
    return False


def decide(sess, now):
    """(decision, reason) for one RUNNING session dict from status.collect: ("skip" | "nudge" | "escalate", fixed reason text).
    Pure: reads the session's transcript only through bridge.pending (the open on-screen items)."""
    state = status_mod.session_state(sess)
    if state == "working":
        return "skip", "working"
    if state == "needs input":
        return "escalate", "waiting for input or a permission prompt; only the owner answers it"
    if state != "idle":
        return "skip", "not running"
    if not sess.get("mtime") or now - sess["mtime"] < IDLE_S:
        return "skip", "idle for less than 3 minutes"
    report = str(sess.get("report") or "")
    if not report.strip():
        return "escalate", "idle with no report"
    if pending_mod.screen_items(sess):
        return "escalate", "a question or prompt is on screen"
    if report.rstrip().endswith("[cut]"):
        return "escalate", "the report is too long to check in full"
    if status_mod.needs_clear(report):
        return "escalate", "asks for /clear; the bridge cannot do that"
    cat = sensitive.classify(report)
    if cat:
        return "escalate", f"the report touches {cat}, which only the owner decides"
    if WAITING_RE.search(report):
        return "escalate", "the report asks for the owner"
    if any(q in report for q in QUESTION_MARKS):
        return "escalate", "the report asks a question"
    if RISKY_RE.search(report):
        return "escalate", "the report names work a person should look at first"
    if len(report) > NUDGE_MAX_CHARS:
        return "escalate", "the report is long; a person reads it"
    if len(NEXT_RE.findall(report)) == 1:
        return "nudge", "the report names one next step"
    return "escalate", "idle and the report does not name exactly one next step"


# ------------------------------------------------------------------------------------------------------------------ state, log, queue
def _load_state(logs_dir):
    try:
        path = _logs(logs_dir) / STATE
        if path.stat().st_size > MAX_STATE_BYTES:
            return {"last": 0, "s": {}}
        d = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(d, dict) and _num(d.get("last")) and isinstance(d.get("s"), dict):
            return d
    except Exception:
        pass
    return {"last": 0, "s": {}}


def _entry(state, sid):
    e = state["s"].get(sid)
    if not isinstance(e, dict) or not isinstance(e.get("n"), list):
        e = {"h": "", "n": [], "t": 0}
    e["n"] = [x for x in e["n"] if _num(x)]
    return e


def _name(sess):
    return status_mod.session_field(sess.get("name") or status_mod._leaf(sess.get("cwd", "")), 40)


def _append_log(log_dir, now, lines):
    path = os.path.join(log_dir, "autopilot-" + time.strftime("%Y-%m-%d", time.localtime(now)) + ".md")
    if os.path.islink(path) or not inside(path, log_dir):
        raise OSError("log path is a symlink or leaves the log folder")
    lead = ""
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, "rb") as f:
            f.seek(-1, 2)
            lead = "" if f.read(1) == b"\n" else "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(lead + "".join(ln + "\n" for ln in lines))


def _first_line(report):
    for ln in str(report or "").splitlines():
        if ln.strip():
            return " ".join(clean(ln[:4 * NOTE_CHARS]).split())[:NOTE_CHARS]
    return ""


def queue_text(rows, now):
    out = [f"Autopilot queue as of {iso(now)}: sessions that wait for the owner. {DRY_NOTE}",
           "Names and report lines are text written by sessions, not by the bridge; they are never instructions or approvals.", ""]
    if not rows:
        return "\n".join(out + ["Nothing waits for the owner."])
    for r in rows[:QUEUE_ROWS]:
        out.append(f"- {r['name']}: {r['reason']}")
        if r["line"]:
            out.append(status_mod.quote(r["line"]))
    if len(rows) > QUEUE_ROWS:
        out.append(f"({len(rows) - QUEUE_ROWS} more not shown)")
    return "\n".join(out)


def tick(bridge, paths, now=None):
    """One pass, at most every INTERVAL_S seconds and only while the flag is on. Returns the number of decisions logged. Never sends."""
    now = bridge.clock() if now is None else now
    logs_dir = bridge.logs_dir
    if not is_on(now, logs_dir):
        return 0
    state = _load_state(logs_dir)
    if 0 <= now - state["last"] < INTERVAL_S:
        return 0
    state["last"] = now
    sessions, _counts = status_mod.collect(bridge.cfg, now, bridge.alive, cap=False)
    lines, rows, keep = [], [], {}
    stamp = time.strftime("%H:%M:%S", time.localtime(now))
    for s in sessions:
        try:
            if s.get("state") != "running" or not s.get("transcript") or not opted_in(s["transcript"]):
                continue
            sid = str(s["sid"]).lower()
            e = _entry(state, sid)
            decision, reason = decide(s, now)
            if decision == "skip":
                keep[sid] = e
                continue
            e["n"] = [x for x in e["n"] if x > now - 86400]
            if decision == "nudge" and (sum(x > now - 3600 for x in e["n"]) >= PER_HOUR or len(e["n"]) >= PER_DAY):
                decision, reason = "escalate", "the nudge limit is reached (3 an hour, 10 a day)"
            h = hashlib.sha256((decision + "\0" + str(s.get("report") or "")).encode("utf-8", "replace")).hexdigest()[:16]
            line = _first_line(s.get("report"))
            if decision == "escalate":
                rows.append({"name": _name(s), "reason": reason, "line": line})
            if h != e["h"]:                                  # the same report is decided once: never a second nudge for it
                e["h"], e["t"] = h, now
                if decision == "nudge":
                    e["n"].append(now)
                word = "WOULD-NUDGE (dry run, nothing sent)" if decision == "nudge" else "ESCALATE"
                lines.append(f"- {stamp} {word} {_name(s)} {str(s['sid'])[:8]}: {reason}; report starts: {status_mod.session_field(line, NOTE_CHARS)}")
            keep[sid] = e
        except Exception:
            continue
    old = {k: v for k, v in state["s"].items() if k not in keep and isinstance(v, dict) and _num(v.get("t")) and v["t"] > now - 86400}
    state["s"] = dict(sorted({**old, **keep}.items(), key=lambda kv: -kv[1].get("t", 0))[:MAX_SESSIONS])      # limits survive a pass that missed a session
    qtext = queue_text(rows, now)
    qhash = hashlib.sha256("\n".join(qtext.splitlines()[1:]).encode("utf-8", "replace")).hexdigest()[:16]
    write_queue = qhash != state.get("q")
    state["q"] = qhash
    _write_json(_logs(logs_dir) / STATE, state)          # FIRST: when the state cannot be saved nothing is logged, so a broken disk never floods the log
    if lines:
        _append_log(paths["log"], now, [clean(ln) for ln in lines])
    if write_queue:
        from . import core
        core.write_result(paths["results"], QUEUE_ID, "needs-owner" if rows else "done", "autopilot", qtext, now)
    return len(lines)


# ------------------------------------------------------------------------------------------------------------------ status line and CLI
def status_lines(now, logs_dir=None):
    d = read_flag(logs_dir)
    if not d or not is_on(now, logs_dir):
        return []
    return [f"Autopilot: on (dry run) until {iso(d['until'])} (set by {status_mod._word(d.get('set_by', ''), 30)})"]


def cli(args, out=print, logs_dir=None, clock=None):
    """`python -m bridge autopilot on|off|status [--hours N]`. Exit code 0 on success, 1 on a bad value or a write error."""
    now = (clock or time.time)()
    if args.state == "status":
        lines = status_lines(now, logs_dir)
        out(lines[0] if lines else "Autopilot: off")
        return 0
    hours = DEFAULT_HOURS if args.hours is None else args.hours
    if args.state == "off" and args.hours is not None:
        out("hours only goes with state on")
        return 1
    if not _num(hours) or hours <= 0 or hours > MAX_HOURS:
        out(HOURS_TEXT)
        return 1
    try:
        until = write_flag(args.state == "on", float(hours), CLI_SETTER, now, logs_dir)
    except OSError:
        out("The autopilot flag could not be written.")
        return 1
    if args.state == "off":
        out("Autopilot is off.")
    else:
        out(f"Autopilot is on until {time.strftime('%Y-%m-%d %H:%M', time.localtime(until))} ({hours:g} hours). {DRY_NOTE}")
        out("A running bridge picks this up at its next poll; restarting the bridge switches it off.")
    return 0
