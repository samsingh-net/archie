"""The loop guard, one rule for `send` and `start` tasks that replaces the removed send limits.

If the SAME message (SHA-256 of the body with white space stripped and collapsed and lower-cased) arrives for the same pair, more than
`loop_guard.repeats` (default 3) times within `loop_guard.window_s` (default 600) seconds, the bridge delivers nothing, pauses that pair and flags it
for the owner. The pair is (the task's sender `from`, the resolved target): for `send` the target session's id, for `start` the target folder's real path.
The 4th identical task inside the window is answered `needs-owner` with a FIXED text; from then on EVERY send or start for that pair gets a fixed
"paused" `needs-owner` until the owner clears it by hand with `python -m bridge unpause` (no task action can). The owner is flagged once per pause: the bridge's
fixed notification (notify.LOOP_TEXT) and one console line. Only hashes are kept in the state file; no task text.

The guard runs after the origin check and the sender check and before any lane work (send: right after the target is resolved; start: after the
folder checks, before the working-session count and the start slot). `status` and `status-digest` never reach it."""
import time

from . import limits
from . import notify as notify_mod
from .redact import clean
from .text import harden, no_mentions

TRIPPED = ("Loop guard: the same message was sent to this session more than {n} times in {m} minutes. This sender-and-session pair is paused "
           "until the owner clears it. Nothing was delivered.")
TRIPPED_START = ("Loop guard: the same start message was sent for this folder more than {n} times in {m} minutes. This sender-and-folder pair is "
                 "paused until the owner clears it. Nothing was started.")
PAUSED = ("Loop guard: this sender-and-{what} pair is paused until the owner clears it (`python -m bridge unpause`). Nothing was delivered.")
PAUSED_START = ("Loop guard: this sender-and-folder pair is paused until the owner clears it (`python -m bridge unpause`). Nothing was started.")
BUSY = "Loop guard: its state file is busy right now, so nothing was delivered. Send it again in a moment."
LOST = ("Loop guard: the loop guard's state is missing (it held pauses before). Nothing was delivered. To reset it, the owner runs `python -m bridge unpause all` "
        "by hand.")
LOG_LINE = "bridge: loop guard paused a sender-and-target pair (the same message repeated); nothing was delivered"


def _minutes(window_s):
    m = window_s / 60.0
    return f"{m:g}"


def check(bridge, kind, ident, label, body, record=True):
    """None when the task may go on, else (status, fixed text). `kind` is "send" or "start"; `ident` the target's id (session id / real folder
    path); `label` a folder path (and short session id) shown by `unpause --list`. Raises limits.StateError when the state file is unusable (the
    caller already maps that to needs-owner). The sender is `bridge.cur["sender"]`. `record=False` (a task the bridge retries by itself after it
    waited for a courier slot): a paused pair still refuses, but the message is not counted a second time."""
    cfg = bridge.cfg["loop_guard"]
    sender = bridge.cur.get("sender", "")
    delivered = no_mentions(harden(body))                      # the form the wrapper embeds: invisible characters, fullwidth forms, `@` do not make a "different" message
    try:
        verdict = bridge.gate.loop_check(sender, ident, kind, label, delivered, cfg["repeats"], cfg["window_s"], record=record)
    except limits.StateBusy:
        return "needs-owner", BUSY
    if verdict == "lost":
        return "needs-owner", LOST
    if verdict == "ok":
        return None
    if verdict == "paused":
        return "needs-owner", (PAUSED_START if kind == "start" else PAUSED.format(what="session"))
    bridge.log(LOG_LINE)
    bridge._send_notice(notify_mod.LOOP_TEXT)                 # once per pause: only the call that created the pause gets here
    text = TRIPPED_START if kind == "start" else TRIPPED
    return "needs-owner", text.format(n=cfg["repeats"], m=_minutes(cfg["window_s"]))


def list_lines(gate):
    """The lines of `python -m bridge unpause --list`: a number, the sender, send or start, the target (a folder and a short session id), when."""
    out = []
    for i, p in enumerate(gate.loop_pauses(), 1):
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p["since"]))
        out.append(f"{i}. sender {clean(p['sender'])}, {p['kind']}, target {clean(p['target'])}, paused since {when}")
    return out

