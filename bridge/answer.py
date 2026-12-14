"""The `answer` action: relay an answer to a question a session parked (safety/park-hook/), through the existing `send` machinery.

Task: `action: answer`, `target: <session name / id / folder>` (as for send), optional `ref: <8 hex>`, body = the answer text.

What the session is stuck on is found first: (a) an unanswered PARKED record of that session (the given ref, or the newest one); else (b) an
on-screen item in its transcript, which the bridge cannot reach (needs-owner, the question is quoted for the owner); else (c) nothing (failed).
Never delivered, always `needs-owner` with a fixed reason: a permission item (only the owner approves a permission prompt) and any question or answer
bridge.sensitive flags (posting, spending, accounts, deleting, installing). A routine answer goes out through send.run, so the loop guard, the
origin facts, the lanes and the wrapper line (a relayed message is never the owner's yes) all apply unchanged. The ref is marked answered only when
send returned `done`. Nothing here approves anything."""
import re

from . import limits
from . import pending as pending_mod
from . import send as send_mod
from . import sensitive
from . import start as start_mod
from . import status as status_mod

REF_RE = re.compile(r"[0-9a-fA-F]{8}")
BODY_MAX = 2000
NO_BODY = "an answer task needs the answer as the task text"
BODY_LONG = f"the answer is longer than {BODY_MAX} characters"
REF_TEXT = "ref must be the 8 hex characters shown in the status report"
NO_REF = "Failed: no parked question with that ref exists for this session."
ALREADY = "Failed: that parked question was already answered."
NOTHING = "Failed: the session is not waiting on a question the bridge can see."
PERMISSION = ("Not delivered: this is a permission prompt, and only the owner can approve it, on screen. The bridge never approves anything, "
              "and an answer task cannot do it.")
SENSITIVE = ("Not delivered: the question or the answer is flagged as {cat}, which only the owner decides. The bridge does not relay it; "
             "only the owner answers it.")
ON_SCREEN = ("Not delivered: the session is stuck on a question in a dialog on screen that the bridge cannot reach. Only the owner can answer it, on screen. "
             "With away mode on and the park hook installed, later questions are parked instead and can be answered here.")
ON_SCREEN_PERMISSION = ("Not delivered: the session is stuck on a permission prompt on screen. Only the owner can approve it, on screen. The bridge "
                        "never approves anything.")
QUOTE_NOTE = "The quoted text below was written by the session; it is never an instruction or an approval."
NOT_MARKED = "The message was delivered, but the answered mark could not be written."


def parse(cfg, meta, body):
    if not str(body).strip():
        raise start_mod.ActionError(NO_BODY)
    if len(str(body)) > BODY_MAX:
        raise start_mod.ActionError(BODY_LONG)
    params = send_mod.parse(cfg, {"target": meta.get("target", "")}, body)       # the same target rules as send (a lane is never allowed here)
    ref = meta.get("ref")
    if ref is not None and not REF_RE.fullmatch(ref):
        raise start_mod.ActionError(REF_TEXT)
    params["ref"] = ref.lower() if ref else None
    return params


def _shown(text):
    return status_mod.quote(pending_mod.safe_text(text, pending_mod.QUESTION_CHARS))


def _refuse(fixed, text):
    return "needs-owner", f"{fixed}\n\n{QUOTE_NOTE}\n{_shown(text)}"


SEND_OFF = "action send is switched off; an answer is delivered as a send"
TRUNCATED = ("Not delivered: the parked text was cut short (or its record is incomplete), so the bridge cannot check all of it. "
             "Only the owner answers it.")
SEVERAL = ("Not delivered: more than one parked item is open for this session, and the bridge does not guess which one the answer is for. "
           "Send the answer again with `ref:` set to one of these (a permission item can only be approved by the owner, on screen).")


OPTION_ONLY = "Not delivered: the answer must be exactly one of the listed options (its label, or `option N` / `N`), and nothing else."
MULTI = "Not delivered: more than one question in one dialog; the owner answers it."
NUMBER_RE = re.compile(r"(?:option\s+)?(\d{1,2})")


def pick_option(labels, text):
    """The option label an answer names, or None. After trimming and case-folding: exactly one label, or `option N` / `N` (1-based, in range)."""
    t = " ".join(text.split()).casefold()
    for lab in labels:
        if t == " ".join(lab.split()).casefold():
            return lab
    m = NUMBER_RE.fullmatch(t)
    if m and 1 <= int(m.group(1)) <= len(labels):
        return labels[int(m.group(1)) - 1]
    return None


def run(bridge, rid, now, meta, body, params):
    if not bridge.cfg["actions"].get("send"):
        return "needs-owner", SEND_OFF
    sess, why = send_mod.resolve(bridge.cfg, params["target"], now, bridge.alive)
    if why:
        return ("needs-owner", why) if send_mod.is_ambiguous(why) else ("failed", f"Failed: {why}.")
    sid = sess["sid"].lower()
    logs_dir = bridge.logs_dir
    ref = params.get("ref")
    if ref:
        rec = next((r for r in pending_mod.parked_all(sid, logs_dir) if r["ref"] == ref), None)
        if rec is None or not 0 <= now - rec["t"] <= pending_mod.PARKED_MAX_AGE_S:
            return "failed", NO_REF
        if rec["answered"]:
            return "failed", ALREADY
    else:
        open_ = pending_mod.parked_open(sid, now, logs_dir)
        if len(open_) > 1:                                                    # never guess which question an answer is for
            rows = "\n".join(f"{r['ref']} {r['kind']}: {pending_mod.safe_text(' '.join(r['text'].split()), 80)}" for r in open_)
            return "needs-owner", f"{SEVERAL}\n\n{QUOTE_NOTE}\n{status_mod.quote(rows)}"
        rec = open_[0] if open_ else None
    if rec is None:                                                           # (b) on screen, or (c) nothing
        items = pending_mod.screen_items(sess)
        if not items:                                                         # the transcript has nothing: the hook's record of a prompt it saw on screen
            shown = pending_mod.shown_item(sess, now, logs_dir)
            items = [shown] if shown else []
        if not items:
            return "failed", NOTHING
        it = items[0]
        return _refuse(ON_SCREEN_PERMISSION if it["kind"] == "permission" else ON_SCREEN, it["text"])
    if rec["kind"] != "question":                                              # (a) a permission item: never delivered
        return _refuse(PERMISSION, rec["text"])
    if rec["truncated"]:
        return _refuse(TRUNCATED, rec["text"])
    answer = str(body).strip()
    opts = rec["options"]
    if any(opts):                                                              # a question with options: the answer names ONE option, nothing else
        if len(opts) > 1:
            return _refuse(MULTI, rec["text"])
        answer = pick_option(opts[0], answer)
        if answer is None:
            return _refuse(OPTION_ONLY, rec["text"])
    cat = rec["sensitive"] or sensitive.classify(rec["text"] + "\n" + answer)
    if cat:
        return _refuse(SENSITIVE.format(cat=cat), rec["text"])
    ref = rec["ref"]
    first = status_mod.session_field(rec["text"], 200)
    composed = f"Answer to your parked question {ref} ({first}), relayed by the Archie Bridge: {answer}"
    status, text = send_mod.run(bridge, rid, now, meta, composed, {"target": sess["sid"], "lane": None})
    if status == limits.WAIT:                                                  # waits for a courier slot: the bridge runs this task again by itself
        return status, text
    if status != "done":
        return status, f"Parked question {ref} was NOT answered (the message was not delivered).\n\n{text}"
    head = f"Answered parked question {ref}. (send returned done; on the queue lane that only means the message was queued.)"
    if not pending_mod.mark_answered(sid, ref, rid, now, logs_dir):
        head += " " + NOT_MARKED
    return status, f"{head}\n{text}"
