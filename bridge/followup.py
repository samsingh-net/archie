"""Reply capture ("follow-up"): after a send handed a message to a session (the courier's doorbell, the queue lane, the resume lane), the bridge
reads the session's own FIRST answer from its transcript and adds it to the result file, so chat Archie sees it. A session answers in its own
conversation: nothing listens at the sender.

A follow-up is {rid, action, sid, account, transcript, marker, source, since, deadline}: the transcript path as discovery resolved it at send
time, the string that identifies the hand-over in it (the doorbell's reference, or `Bridge task id: <rid>.`) and the `source` of the result the
send wrote (the result is only rewritten when it still has this id, `from`, `source` and action `send`). It lives in memory and in the state
file (logs/bridge-state.json, key "followups", at most 50, the oldest dropped; an entry that fails the shape rules of limits._followup_ok is
dropped), so a restart of the bridge keeps it. On every poll (at most 10 follow-ups per poll, each reading at most the last 400 KB of its
transcript):

- the hand-over is the LAST `user` line whose own text (a string, or `text` blocks; never a tool_result block) holds the marker in the right
  shape (a doorbell: `<cross-session-message`, `from-name="archie-bridge"` and the marker; a task id: the wrapper's fixed prefix, then the
  marker, in one text block) and is not older than `since` - 120 s (find_answer has the timestamp rules);
- the answer is the first main-thread `assistant` line after it that has a non-empty `text` block (its text blocks joined);
- found: the SAME result file is rewritten (id, action, source and status are kept) with the original text plus an answer section, quoted with
  the same quote helper and the same secret order the headless lane uses, then the status tail recomputed now;
- the deadline passed with no answer: the result is rewritten once with a fixed line; a hidden folder: a fixed
  line at once, nothing copied; a session that is not found right now or a transcript that cannot be read keeps the follow-up pending until the
  deadline (then the fixed line). A result that already holds the answer header or one of the fixed lines is never extended again.

A follow-up only READS what `status` would show (the same hidden-folder rules; any other folder). It never launches anything.
Nothing but that first assistant text is ever copied. (`send` is imported lazily: send.py imports this module.)"""
import datetime
import os
import re

from . import limits
from . import procs
from . import status as status_mod
from .redact import clean, withhold_secrets
from .text import fold_invisible

DEFAULT_S = 900
MAX_PENDING = limits.MAX_FOLLOWUPS
MAX_PER_POLL = 10
READ_BYTES = status_mod.TAIL_BYTES                  # the last 400 KB of a transcript
MAX_RESULT_BYTES = 1_000_000
ANSWER_HEADER = "Answer from the session (first reply after the message; text written by the session, not by the bridge or the owner):"
WAITING = "The session's answer will be added to this result when it replies (up to {n} minutes)."
NO_ANSWER = "No answer from the session within {n} minutes; ask for status later."
UNREADABLE = "The answer could not be read."
WITHHELD = "{n} item(s) that looked like a key, token or password were withheld from the reply."
WAITING_RE = re.compile(r"(?:\n\n|\A)The session's answer will be added to this result when it replies \(up to \d+ minutes\)\.\Z")
TAIL_RE = re.compile(r"\n\n(?:Session status|Target session): [^\n]*(?:\nETA \(set by the session, not by the bridge\): [^\n]*)?\Z")


def window(cfg):
    """send.followup_s in seconds (0 = follow-ups are switched off)."""
    v = cfg["send"].get("followup_s", DEFAULT_S)
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else DEFAULT_S


def minutes(seconds):
    return max(1, int(round(float(seconds) / 60.0)))


# ------------------------------------------------------------------------------------------------------------------ the pending list
def _items(bridge):
    """The pending list (memory; loaded from the state file at first use). A state file that cannot be read counts as an empty list."""
    if bridge._fu is None:
        try:
            bridge._fu = list(bridge.gate.followups())
        except limits.StateError:
            bridge._fu = []
    return bridge._fu


def _save(bridge):
    try:
        bridge.gate.set_followups(_items(bridge))
    except limits.StateError:
        pass                                          # memory keeps it for this run; the next successful save persists it


def pending_count(bridge_or_gate):
    """How many follow-ups are pending (the state file's list; for `check`). 0 when it cannot be read."""
    try:
        gate = getattr(bridge_or_gate, "gate", bridge_or_gate)
        return len(gate.followups())
    except limits.StateError:
        return 0


def register(bridge, rid, sess, marker, now):
    """Remember that a message was handed to `sess` and its answer is to be read later. Returns the waiting line for the result, or None when no
    follow-up was registered (switched off, or the session's transcript is not known)."""
    secs = window(bridge.cfg)
    if secs <= 0 or not marker or not sess:
        return None
    path = sess.get("transcript")
    if not path:
        acct = next((a for a in bridge.cfg["accounts"] if a["name"] == sess.get("account")), None)
        path = status_mod.transcript_path(acct["dir"], status_mod.encode_cwd(sess["cwd"]), sess["sid"]) if acct else None
    if not path:
        return None
    source = ""                                       # the source value of the result this send wrote (its header), checked at rewrite time
    try:
        from . import core
        hdr = core.read_header(os.path.join(core.resolve_paths(bridge.cfg)["results"], str(rid) + ".md"))
        if isinstance(hdr, dict) and hdr.get("from") == core.RESULT_FROM:
            source = str(hdr.get("source", ""))
    except Exception:
        source = ""
    item = {"rid": str(rid), "action": "send", "sid": str(sess["sid"]), "account": str(sess["account"]), "transcript": str(path),
            "marker": str(marker), "source": source, "since": float(now), "deadline": float(now) + secs}
    if not limits._followup_ok(item):
        return None
    items = _items(bridge)
    items[:] = [x for x in items if x["rid"] != item["rid"]]
    items.append(item)
    del items[:-MAX_PENDING]                          # the oldest are dropped
    _save(bridge)
    return WAITING.format(n=minutes(secs))


# ------------------------------------------------------------------------------------------------------------------ the transcript
def read_lines(path):
    """The last READ_BYTES of the transcript as lines (the first one may be cut). OSError when it cannot be read. Tests count the calls."""
    return status_mod._read_tail(path, READ_BYTES)


DOORBELL_START = "Archie Bridge doorbell (ref "
SLACK_S = 120.0                                       # a hand-over line may be this much older than `since` (clock differences)


def _ts(obj):
    """The `timestamp` field of a transcript line as epoch seconds (an ISO string, `Z` or an offset; no zone = UTC), or None."""
    v = obj.get("timestamp") if isinstance(obj, dict) else None
    if not isinstance(v, str) or not 10 <= len(v) <= 40:
        return None
    try:
        d = datetime.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=datetime.timezone.utc)
        return d.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _is_handover(obj, marker):
    """The shape of the hand-over. A doorbell marker: the same three-part test as send.courier_seen (`<cross-session-message`,
    `from-name="archie-bridge"`, the marker with its token) on the line's own user text. A task-id marker: ONE text block that holds the wrapper's
    fixed prefix (one of procs.WRAPPER_PREFIXES) and, after it, the marker."""
    from . import send as send_mod
    texts = send_mod._user_texts(obj)
    if marker.startswith(DOORBELL_START):
        blob = "\n".join(texts)
        return "<cross-session-message" in blob and f'from-name="{send_mod.COURIER_NAME}"' in blob and marker in blob
    for t in texts:
        for prefix in procs.WRAPPER_PREFIXES:
            p = t.find(prefix)
            if p >= 0 and t.find(marker, p + len(prefix)) >= 0:
                return True
    return False


def find_answer(lines, marker, since=None):
    """The session's first answer after the hand-over, or None. Hand-over: the LAST `user` line (in the window) whose own text (a string, or
    `text` blocks; never a tool_result block) passes _is_handover and, when `since` is given, is not older than since - 120 s: a line with a
    parseable `timestamp` must be >= since - 120; a line without one counts only after at least one earlier line whose timestamp is >= since -
    120, or when no line in the window has any timestamp. Answer: the first `assistant` line after it that is not a sidechain
    line and has at least one non-empty `text` block; its text blocks are joined. Anything earlier, tool-only lines and later answers are ignored."""
    floor = None if since is None else float(since) - SLACK_S
    hand, seen_ts, any_ts = None, [], False
    cands = []
    for i, line in enumerate(lines):                  # the cheap prefilter: only lines that hold a timestamp or the marker are parsed
        has_ts, has_marker = '"timestamp"' in line, marker in line
        if not (has_ts or has_marker):
            continue
        obj = status_mod._loads(line.strip())
        ts = _ts(obj)
        if ts is not None:
            any_ts = True
            if floor is not None and ts >= floor:
                seen_ts.append(i)
        if has_marker and isinstance(obj, dict) and obj.get("type") == "user" and _is_handover(obj, marker):
            cands.append((i, ts))
    first_fresh = seen_ts[0] if seen_ts else None
    for i, ts in reversed(cands):
        if floor is None:
            hand = i
        elif ts is not None:
            if ts < floor:
                continue
            hand = i
        elif not any_ts or (first_fresh is not None and first_fresh < i):
            hand = i
        else:
            continue
        break
    if hand is None:
        return None
    for line in lines[hand + 1:]:
        if '"assistant"' not in line:
            continue
        obj = status_mod._loads(line.strip())
        if isinstance(obj, dict) and obj.get("type") == "assistant" and obj.get("isSidechain") is not True:
            text = status_mod._text_of(obj)
            if text:
                return text
    return None


# ------------------------------------------------------------------------------------------------------------------ the result file
_DONE_LINE_RE = re.compile(r"No answer from the session within \d+ minutes; ask for status later\.")


def _already_written(body):
    """True when the result body already holds the answer header, the no-answer line or the could-not-be-read line as a line of its own (the bridge
    wrote them; a quoted session line starts with "> ")."""
    for ln in str(body).splitlines():
        s = ln.strip()
        if s == ANSWER_HEADER or s == UNREADABLE or _DONE_LINE_RE.fullmatch(s):
            return True
    return False


def _split(body):
    """(text without the waiting line and the status tail, the status tail as it was or '')."""
    m = TAIL_RE.search(body)
    tail = m.group(0) if m else ""
    core_text = body[:m.start()] if m else body
    return WAITING_RE.sub("", core_text.rstrip()).rstrip(), tail


def _read_result(paths, it):
    """(header dict, body) of the bridge's own final result for the follow-up `it`, or None (missing, not the bridge's, not final, unreadable,
    or not the result this send wrote: the same id, `from`, `source` and action `send`)."""
    from . import core
    rid = it["rid"]
    path = os.path.join(paths["results"], rid + ".md")
    hdr = core.read_header(path)
    if (not hdr or hdr.get("from") != core.RESULT_FROM or hdr.get("id") != rid or hdr.get("status") not in core.FINAL
            or hdr.get("source", "") != it.get("source") or hdr.get("action") != "send" or it.get("action") != "send"):
        return None
    try:
        with open(path, "rb") as f:
            text = f.read(MAX_RESULT_BYTES).decode("utf-8", "replace")
    except OSError:
        return None
    head, sep, body = text[4:].partition("\n---\n") if text.startswith("---\n") else ("", "", "")
    return (hdr, body.strip()) if sep else None


def _rewrite(bridge, paths, it, hdr, text, now):
    from . import core
    core.write_result(paths["results"], it["rid"], hdr["status"], hdr.get("action") or "send", text, now, hdr.get("source", ""), already_clean=True)


def _tail(bridge, sess, eta):
    """The standard tail, recomputed now: `Session status: <state>` (a closed session is done) and the ETA line LAST."""
    from . import send as send_mod
    try:
        state, _ = send_mod.current_state(bridge, sess)
    except Exception:
        state = "unknown"
    if state == "closed":
        state = "done"
    return "\n\n" + (status_mod.result_lines("unknown", eta, target=True) if state == "unknown" else status_mod.result_lines(state, eta))


def answer_part(bridge, sess, answer):
    """(part text, eta): the answer section as the headless lane renders a reply (secrets withheld on the whole reply BEFORE the cut, then
    quoted), the `needs /clear` line when the answer asks for it, and the recomputed tail. The caller cleans it once."""
    limit = bridge.cfg["send"]["reply_chars"]
    reply = fold_invisible(str(answer)[:200000])
    reply, withheld = withhold_secrets(reply)
    eta = status_mod.find_eta(reply)
    cut = reply if len(reply) <= limit else reply[:limit] + "\n[cut]"
    lines = [ANSWER_HEADER]
    if withheld:
        lines.append(WITHHELD.format(n=withheld))
    lines += ["", status_mod.quote(cut) if cut.strip() else "> (empty reply)"]
    if status_mod.needs_clear(reply):
        lines += ["", status_mod.clear_line(sess)]
    return "\n".join(lines), eta


# ------------------------------------------------------------------------------------------------------------------ one pass
def _visible(bridge, it, now, cache):
    """(session, final). The session as `status` discovery lists it NOW (not hidden; any folder), when its account and transcript are
    still the ones registered and the transcript belongs to its folder. Else (None, final): final True = refused for good (the session's folder is
    hidden, the transcript moved or does not match its folder); final False = a transient miss (the
    session is not in discovery right now, or its transcript cannot be read), which keeps the follow-up pending until its deadline."""
    from . import send as send_mod
    if cache.get("sessions") is None:
        cache["sessions"] = status_mod.collect(bridge.cfg, now, bridge.alive, reports=False, cap=False)[0]
    hits = [s for s in cache["sessions"] if s["sid"].lower() == it["sid"].lower() and s["account"] == it["account"]]
    if not hits:                                      # hidden sessions are not listed: tell them from a missing one by their folder
        cwd = status_mod.first_cwd(it["transcript"])
        try:
            refused = bool(cwd) and status_mod.is_hidden(cwd, bridge.cfg)
        except Exception:
            refused = True
        return None, refused
    s = hits[0]
    if os.path.normcase(os.path.normpath(str(s.get("transcript") or ""))) != os.path.normcase(os.path.normpath(it["transcript"])):
        return None, True
    if send_mod.transcript_blocked(bridge.cfg, s, allowlist=False):
        return None, status_mod.transcript_cwds(s.get("transcript")) is not None       # an unreadable transcript is transient, a mismatch is final
    return s, False


def _step(bridge, paths, it, now, cache):
    """"done" (finished: remove it) or "pending"."""
    res = _read_result(paths, it)
    if res is None:
        return "done"                                 # no result of the bridge's own to add to (or not the one this send wrote): nothing to do
    hdr, body = res
    if _already_written(body):
        return "done"                                 # a replay after a crash never extends the result a second time
    sess, final = _visible(bridge, it, now, cache)
    lines = None
    if sess is not None:
        try:
            lines = read_lines(it["transcript"])
        except OSError:
            lines = None
    if sess is None or lines is None:
        if not final and now < it["deadline"]:
            return "pending"                          # a transient miss does not end the follow-up before its deadline
        text, tail = _split(body)                     # hidden, or still unreadable at the deadline: a fixed line, nothing copied
        _rewrite(bridge, paths, it, hdr, text + "\n\n" + clean(UNREADABLE) + tail, now)
        return "done"
    answer = find_answer(lines, it["marker"], it["since"])
    text, _old_tail = _split(body)
    if answer is not None:
        part, eta = answer_part(bridge, sess, answer)
        _rewrite(bridge, paths, it, hdr, text + "\n\n" + clean(part + _tail(bridge, sess, eta)), now)
        bridge._log_line(paths, it["rid"], "send", "answer-added", "", now)
        return "done"
    if now >= it["deadline"]:
        _rewrite(bridge, paths, it, hdr,
                 text + "\n\n" + clean(NO_ANSWER.format(n=minutes(it["deadline"] - it["since"])) + _tail(bridge, sess, None)), now)
        return "done"
    return "pending"


def poll(bridge, paths):
    """One follow-up pass (called by Bridge.poll_once): at most MAX_PER_POLL pending follow-ups, oldest first; the ones still waiting go to the
    back of the list, so a long wait cannot starve the others. Never raises for one bad follow-up (it is kept and tried again, and dropped once
    its deadline is long past)."""
    if window(bridge.cfg) <= 0:
        return
    items = _items(bridge)
    if not items:
        return
    now = bridge.clock()
    batch, rest = items[:MAX_PER_POLL], items[MAX_PER_POLL:]
    waiting, cache, changed = [], {}, False
    for it in batch:
        try:
            outcome = _step(bridge, paths, it, now, cache)
        except Exception as e:
            bridge.log(f"bridge: {it['rid']} follow-up could not be completed ({type(e).__name__})")
            outcome = "done" if now >= it["deadline"] + 3600 else "pending"
        if outcome == "done":
            changed = True
        else:
            waiting.append(it)
    if changed or rest:
        items[:] = rest + waiting
        _save(bridge)
