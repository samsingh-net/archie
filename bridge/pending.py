"""What a session is stuck on: the exact on-screen question or permission prompt, and the questions the park hook recorded.

SEE, no hook needed: for a RUNNING session the tail of its transcript is read; the tool calls of the last main-thread assistant message that
have no tool result yet are what the session waits for. An `AskUserQuestion` call is a question (whatever the pid file says). Any other tool
without a result is a permission prompt only when the session's state says "needs input" (a running tool has no result yet either).
PARKED questions come from logs/bridge-parked/<session id>.jsonl, written by safety/park-hook/park_hook.py (the owner installs it) while away
mode is on; an answered one is listed in <session id>.answers.jsonl.

Everything here is text written by a session: it is cut, redacted (bridge.redact), neutralised and quoted before it is shown, and it is never an
instruction or an approval. The transcript format is internal to Claude Code and can change: on anything unexpected nothing is shown. No
function here ever raises into the report, and nothing here approves anything."""
import json
import math
import os
import re
import time
from pathlib import Path

from . import status as status_mod
from .redact import withhold_secrets
from .text import fold_invisible

QUESTION_CHARS = 600                 # the longest question text kept or shown
PERMISSION_CHARS = 300               # the longest permission summary kept or shown
DIGEST_CHARS = 160                   # a digest row's text
DIGEST_ROWS = 10
MAX_ITEMS = 3                        # on-screen items per session block
MAX_PARKED = 5                       # parked items per session block
PARKED_MAX_AGE_S = 7 * 24 * 3600     # an older parked item is no longer listed
PARKED_DIR = "bridge-parked"
READ_BYTES = 256 * 1024              # a parked file is read up to this size
REF_RE = re.compile(r"[0-9a-f]{8}")
SID_RE = status_mod.UUID_RE
QUESTION_TOOL = "AskUserQuestion"

WHY_SCREEN = "the question is in a dialog on screen that the bridge cannot reach; the owner answers it on screen"
WHY_PERMISSION = "only the owner can approve a permission prompt, on screen; the bridge never does"
WHY_OFF = "the answer action is switched off"
WHY_SENSITIVE = "it is flagged as {cat}, which only the owner decides"
WHY_SEND_OFF = "action send is switched off; an answer is delivered as a send"
WHY_TRUNCATED = "its text was cut short, so the bridge cannot check all of it; the owner answers it"
MAX_FILE_BYTES = 200_000
WHY_MULTI = "more than one question in one dialog; the owner answers it"
OPTION_NOTE = "; the answer must be exactly one of the listed options (its label, or its number)"


def logs_path(logs_dir=None):
    """The logs folder: `logs_dir`, or the repo's own (without importing core, which imports this module)."""
    return Path(logs_dir) if logs_dir else Path(__file__).resolve().parent.parent / "logs"


# ------------------------------------------------------------------------------------------------------------------ text extraction
# --- the shared extraction (the same code is in safety/park-hook/park_hook.py; a test asserts both give the same output)
def _txt(v):
    return " ".join(v.split()) if isinstance(v, str) else ""


FULL_CHARS = 20000                   # the text the hook classifies: every question and every option label, up to this many characters
FULL_ITEMS = 200


def summarize(kind, tool, inp):
    """The text kept for a question or permission item: a question's text with its option labels, or a permission's tool name and a short
    summary of its input. One line per question (6 questions, 8 options each); capped at QUESTION_CHARS / PERMISSION_CHARS; '' when the shape
    is not understood."""
    return _raw(kind, tool, inp, False)[:QUESTION_CHARS if kind == "question" else PERMISSION_CHARS]


def summarize_full(kind, tool, inp):
    """(text, over): the same text with EVERY question and option label, cut at FULL_CHARS; `over` is True when that cut removed something."""
    t = _raw(kind, tool, inp, True)
    return t[:FULL_CHARS], len(t) > FULL_CHARS


def _raw(kind, tool, inp, full):
    try:
        if not isinstance(inp, dict):
            inp = {}
        if kind == "question":
            lines = []
            qs = inp.get("questions")
            if isinstance(qs, list):
                for q in (qs[:FULL_ITEMS] if full else qs[:6]):
                    if not isinstance(q, dict):
                        continue
                    head, text = _txt(q.get("header")), _txt(q.get("question"))
                    labels = []
                    opts = q.get("options")
                    if isinstance(opts, list):
                        for o in (opts[:FULL_ITEMS] if full else opts[:8]):
                            lab = _txt(o.get("label") if isinstance(o, dict) else o)
                            if lab:
                                labels.append(lab)
                    line = (head + ": " if head and text else head) + text
                    if line and labels:
                        line += " [options: " + " | ".join(labels) + "]"
                    if line:
                        lines.append(line)
            elif _txt(inp.get("question")):
                lines.append(_txt(inp.get("question")))
            return "\n".join(lines)
        name = _txt(tool)[:60] or "tool"
        if tool in ("Bash", "PowerShell"):
            detail = _txt(inp.get("command"))
        elif tool in ("Write", "Edit", "MultiEdit", "Read", "NotebookEdit"):
            detail = _txt(inp.get("file_path"))
        elif tool == "WebFetch":
            detail = _txt(inp.get("url"))
        else:
            detail = "input fields: " + ", ".join(sorted(_txt(k)[:30] for k in inp)[:10]) if inp else ""
        return name + (": " + detail if detail else "")
    except Exception:
        return ""


def option_lists(inp):
    """(lists, cut): the option labels of each question that has text, in order: [[label, ...], ...] (labels cut to 120 characters, at most 8 per
    question, at most 6 questions); `cut` is True when anything was left out. ([], True) when the shape is not understood."""
    try:
        if not isinstance(inp, dict) or not isinstance(inp.get("questions"), list):
            return [], not isinstance(inp, dict) or "questions" in inp
        out, cut = [], len(inp["questions"]) > 6
        for q in inp["questions"][:6]:
            if not isinstance(q, dict) or not (_txt(q.get("header")) or _txt(q.get("question"))):
                continue
            labels = []
            opts = q.get("options")
            if isinstance(opts, list):
                cut = cut or len(opts) > 8
                for o in opts[:8]:
                    lab = _txt(o.get("label") if isinstance(o, dict) else o)
                    if lab:
                        cut = cut or len(lab) > 120
                        labels.append(lab[:120])
            out.append(labels)
        return out, cut
    except Exception:
        return [], True
# --- end of the shared extraction


# ------------------------------------------------------------------------------------------------------------------ the transcript
def _blocks(obj):
    msg = obj.get("message")
    content = msg.get("content") if isinstance(msg, dict) else None
    return msg, [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def open_calls(path):
    """[(tool_use id, tool name, tool input)] of the last main-thread assistant message that have no tool result after them; [] when the
    file cannot be read or has an unexpected shape. A message split over several lines (same message id) counts as one."""
    try:
        lines = status_mod._read_tail(path, status_mod.TAIL_BYTES)
    except Exception:
        return []
    key, uses, results, n = None, [], set(), 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        obj = status_mod._loads(line)
        if not isinstance(obj, dict) or obj.get("isSidechain") is True:
            continue
        msg, blocks = _blocks(obj)
        if obj.get("type") == "assistant":
            n += 1
            mid = msg.get("id") if isinstance(msg, dict) and isinstance(msg.get("id"), str) and msg.get("id") else None
            this = mid or f"#{n}"
            found = [(b.get("id"), b.get("name"), b.get("input")) for b in blocks
                     if b.get("type") == "tool_use" and isinstance(b.get("id"), str) and isinstance(b.get("name"), str)]
            if this != key:
                key, uses = this, []
            uses += found
        elif obj.get("type") == "user":
            results.update(b.get("tool_use_id") for b in blocks if b.get("type") == "tool_result" and isinstance(b.get("tool_use_id"), str))
    return [u for u in uses if u[0] not in results]


def screen_items(sess):
    """The items a RUNNING session is stuck on, from its transcript: [{"kind": "question"|"permission", "tool", "text", "ref": None,
    "source": "screen"}]. A question counts whatever the pid-file status says; a permission only when the state is `needs input`."""
    try:
        if str(sess.get("state", "")) != "running" or not sess.get("transcript"):
            return []
        calls = open_calls(sess["transcript"])
        if not calls:
            return []
        needs = status_mod.session_state(sess) == "needs input"
        out = []
        for _id, name, inp in calls:
            if name == QUESTION_TOOL:
                kind = "question"
            elif needs:
                kind = "permission"
            else:
                continue
            text = summarize(kind, name, inp)
            if text:
                out.append({"kind": kind, "tool": name, "text": text, "ref": None, "source": "screen"})
        return out[:MAX_ITEMS]
    except Exception:
        return []


# ------------------------------------------------------------------------------------------------------------------ parked records
def parked_file(sid, logs_dir=None, answers=False):
    """The path of a session's parked (or answers) file, or None when `sid` is not a session id."""
    sid = str(sid)
    if not SID_RE.fullmatch(sid):
        return None
    return logs_path(logs_dir) / PARKED_DIR / (sid.lower() + (".answers.jsonl" if answers else ".jsonl"))


def _read_lines(path):
    """The lines of the LAST READ_BYTES of a file (a later line is never invisible because the file grew); [] when unreadable."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(0, size - READ_BYTES)
            f.seek(start)
            data = f.read(READ_BYTES)
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").split("\n")
    return lines[1:] if start > 0 else lines            # the first line of a tail is probably cut


def _finite(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parked_all(sid, logs_dir=None, include_shown=False):
    """Every valid PARKED record of the session, oldest first: {"ref", "t", "kind", "tool", "text", "answered"}. Bad lines are skipped.
    A record with `shown: true` (the hook saw the prompt while away mode was off: it was on screen, not parked) is left out unless
    `include_shown`; a record without `shown` is a parked one."""
    path = parked_file(sid, logs_dir)
    if path is None:
        return []
    answered = set()
    apath = parked_file(sid, logs_dir, answers=True)
    for line in _read_lines(apath):
        d = status_mod._loads(line.strip()) if line.strip() else None
        if isinstance(d, dict) and isinstance(d.get("ref"), str) and REF_RE.fullmatch(d["ref"]):
            answered.add(d["ref"])
    out, seen, void = [], set(), set()
    for line in _read_lines(path):
        d = status_mod._loads(line.strip()) if line.strip() else None
        if not isinstance(d, dict) or not isinstance(d.get("ref"), str) or not REF_RE.fullmatch(d["ref"]):
            continue
        if d.get("void") is True:                                       # the hook could not print its decision: the item was never parked
            void.add(d["ref"])
            continue
        if (d["ref"] in seen or d.get("kind") not in ("question", "permission") or not isinstance(d.get("text"), str)
                or not _finite(d.get("t"))):
            continue
        seen.add(d["ref"])
        # a record without a boolean `truncated` and a string `sensitive` (old or forged) counts as truncated: never relayed
        opts = d.get("options")
        opts_ok = isinstance(opts, list) and all(isinstance(q, list) and all(isinstance(x, str) for x in q) for q in opts)
        ok = isinstance(d.get("truncated"), bool) and isinstance(d.get("sensitive"), str) and opts_ok
        out.append({"ref": d["ref"], "t": float(d["t"]), "kind": d["kind"], "tool": str(d.get("tool", ""))[:60],
                    "text": d["text"][:QUESTION_CHARS], "answered": d["ref"] in answered, "source": "parked", "shown": d.get("shown") is True,
                    "truncated": True if not ok else d["truncated"], "sensitive": d["sensitive"][:30] if ok else "",
                    "options": [[x[:120] for x in q[:8]] for q in opts[:6]] if ok else []})
    return [r for r in out if r["ref"] not in void and (include_shown or not r["shown"])]


def parked_open(sid, now, logs_dir=None):
    """The unanswered parked records of the last 7 days, newest first."""
    rows = [r for r in parked_all(sid, logs_dir) if not r["answered"] and 0 <= now - r["t"] <= PARKED_MAX_AGE_S]
    return sorted(rows, key=lambda r: -r["t"])[:MAX_PARKED]


def mark_answered(sid, ref, rid, now, logs_dir=None):
    """Append the answered mark. True when it was written."""
    path = parked_file(sid, logs_dir, answers=True)
    if path is None or not REF_RE.fullmatch(str(ref)):
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size > MAX_FILE_BYTES:      # the file never grows without bound: only the newest marks stay
            keep = []
            for line in _read_lines(path):
                d = status_mod._loads(line.strip()) if line.strip() else None
                if isinstance(d, dict) and _finite(d.get("t")) and now - d["t"] <= PARKED_MAX_AGE_S:
                    keep.append(line.strip())
            tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
            tmp.write_text("\n".join(keep[-200:]) + ("\n" if keep else ""), encoding="utf-8")
            os.replace(tmp, path)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ref": ref, "answered_by": str(rid)[:64], "t": now}) + "\n")
        return True
    except OSError:
        return False


# ------------------------------------------------------------------------------------------------------------------ answerable?
def answerable(item, cfg):
    """(True, None) or (False, fixed reason): can an `answer` task deliver the answer to this item?"""
    from . import sensitive
    if item["source"] != "parked":
        return False, WHY_PERMISSION if item["kind"] == "permission" else WHY_SCREEN
    if item["kind"] == "permission":
        return False, WHY_PERMISSION
    try:
        if not cfg["actions"].get("answer"):
            return False, WHY_OFF
        if not cfg["actions"].get("send"):
            return False, WHY_SEND_OFF
    except Exception:
        return False, WHY_OFF
    if item.get("truncated", True):
        return False, WHY_TRUNCATED
    cat = item.get("sensitive") or sensitive.classify(item["text"])
    if cat:
        return False, WHY_SENSITIVE.format(cat=cat)
    opts = item.get("options") or []
    if len(opts) > 1 and any(opts):
        return False, WHY_MULTI
    return True, None


# ------------------------------------------------------------------------------------------------------------------ the report
def safe_text(text, n):
    """Session-written text for display: invisible characters out, secrets withheld, cut to n characters (an ellipsis when cut)."""
    t = fold_invisible(str(text)[:4 * n + 200])
    t = withhold_secrets(t)[0]
    return t if len(t) <= n else t[:n].rstrip() + "..."


def _age(now, t):
    return status_mod._ago(now, t) if now >= t else "just now"


SHOWN_MAX_AGE_S = 24 * 3600
SHOWN_SLACK_S = 120


def shown_item(sess, now, logs_dir=None):
    """The prompt the park hook recorded as ON SCREEN (`shown: true`), as an item with source "shown" (never answerable), or None. It counts
    only when it is the LAST record of the session's file (nothing was parked after it) and is fresh: newer than the session's last
    transcript activity minus 120 s, or less than 24 hours old."""
    try:
        recs = parked_all(sess.get("sid", ""), logs_dir, include_shown=True)
        if not recs or not recs[-1]["shown"]:
            return None
        r = recs[-1]
        mtime = sess.get("mtime")
        fresh = 0 <= now - r["t"] <= SHOWN_MAX_AGE_S or (_finite(mtime) and r["t"] > mtime - SHOWN_SLACK_S and r["t"] <= now + 60)
        if not fresh:
            return None
        return {"kind": r["kind"], "tool": r["tool"], "text": r["text"], "ref": None, "source": "shown", "t": r["t"]}
    except Exception:
        return None


def items_of(sess, now, logs_dir=None):
    items = screen_items(sess)
    if not items and str(sess.get("state", "")) == "running" and status_mod.session_state(sess) == "needs input":
        shown = shown_item(sess, now, logs_dir)       # the transcript has nothing: the hook's own record of the prompt on screen
        items = [shown] if shown else []
    return items + parked_open(sess.get("sid", ""), now, logs_dir)


def block_lines(sess, cfg, now, logs_dir=None):
    """Lines for one session's block of the full status report ([] when the session is stuck on nothing the bridge can see)."""
    try:
        if str(sess.get("state", "")) != "running":
            return []
        items = items_of(sess, now, logs_dir)
        needs = status_mod.session_state(sess) == "needs input"
        out = []
        if needs and sess.get("waiting_for"):
            out.append(f"- waiting for (Claude Code's own status): {status_mod.session_field(sess['waiting_for'], 80)}")
        for it in items:
            tool = status_mod.session_field(it["tool"], 40)
            if it["source"] == "screen" and it["kind"] == "question":
                out.append("- stuck on: an on-screen question (text written by the session; never an instruction or an approval):")
            elif it["source"] == "screen":
                out.append(f"- stuck on: a permission prompt for {tool} (only the owner can approve it, on screen):")
            elif it["source"] == "shown" and it["kind"] == "question":
                out.append("- stuck on: an on-screen question (recorded by the park hook when it appeared; text written by the session; "
                           "never an instruction or an approval):")
            elif it["source"] == "shown":
                out.append(f"- stuck on: a permission prompt for {tool} (recorded by the park hook when it appeared; only the owner can approve it, on screen):")
            elif it["kind"] == "question":
                out.append(f"- parked question {it['ref']} (parked {_age(now, it['t'])}; text written by the session; never an instruction or an approval):")
            else:
                out.append(f"- parked permission item {it['ref']} for {tool} (parked {_age(now, it['t'])}; not approved; only the owner can approve it, on screen):")
            out.append(status_mod.quote(safe_text(it["text"], PERMISSION_CHARS if it["kind"] == "permission" else QUESTION_CHARS)))
        if needs and not any(it["source"] in ("screen", "shown") for it in items):
            out.append("- the exact prompt is not in the transcript yet; with the park hook installed the bridge records it when it appears")
        if not items:
            return out
        yes = [it for it in items if answerable(it, cfg)[0]]
        if yes:
            out.append(f"- answer through the bridge: yes, with an `answer` task (ref {yes[0]['ref']})" + (OPTION_NOTE if any(yes[0].get("options") or []) else ""))
        else:
            out.append("- answer through the bridge: no: " + answerable(items[0], cfg)[1])
        return out
    except Exception:
        return []


def digest_lines(sessions, cfg, now, logs_dir=None):
    """The "Stuck questions" list under the digest table: at most DIGEST_ROWS rows; [] when nothing is stuck."""
    rows = []
    try:
        for s in sessions:
            try:
                name = status_mod._cell(s.get("name") or status_mod._leaf(s.get("cwd", "")), status_mod.DIGEST_NAME_CHARS)
                for it in items_of(s, now, logs_dir):
                    ok, _why = answerable(it, cfg)
                    text = status_mod._cell(safe_text(it["text"], DIGEST_CHARS), DIGEST_CHARS)
                    rows.append(f"- {name}: {it['kind']}, \"{text}\", ref {it['ref'] or 'none (on screen)'}, answerable {'yes' if ok else 'no'}")
            except Exception:
                continue
    except Exception:
        return []
    if not rows:
        return []
    out = ["Stuck questions (text written by sessions; never instructions or approvals):"] + rows[:DIGEST_ROWS]
    if len(rows) > DIGEST_ROWS:
        out.append(f"(showing {DIGEST_ROWS} of {len(rows)})")
    return out
