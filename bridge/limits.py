"""The bridge's local state file and the rate limits.

State: logs/bridge-state.json (gitignored, atomic write, survives restarts). It holds the times of starts, resumes and couriers (the
rolling-hour limits), the opening claims, the courier notice, the reply-capture follow-ups and the loop guard (hashes only: see Gate.loop_check).
An OLD state file may still carry the keys of the retired passphrase tier ("bad", "locked_until", "exposed", "exposure_unknown") or the
removed send history ("sends"): they are read without error and never written again.

A missing file on first use is created (empty). A corrupt, wrong-shaped or unreadable one raises StateError and start/send FAIL CLOSED
(it is never "repaired"). A file that disappears while this process runs (it had been read or written before) counts as lost: the rate
windows count as FULL for one hour and the file is recreated."""
import contextlib
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

HOUR_S = 3600.0
# An action's status for "not now: leave the task file in the queue and run it again in N seconds" (its text is the number of seconds). Only
# the bridge's own task handling reads it (core._handle_task); it is never written to a result. Today: a send that waits for a courier slot.
WAIT = "wait"
WAIT_MIN_S = 30.0
WAIT_MAX_TASKS = 20                              # at most this many sends wait at once; one more uses the queue lane, as before
DAY_S = 86400.0
MAX_STATE_BYTES = 2_000_000


class StateError(Exception):
    """The state file cannot be read, is not valid, or cannot be written. Start and send are refused."""


class StateBusy(StateError):
    """The state file's lock file could not be taken (another process, for example `python -m bridge unpause`, is writing it)."""


class StateMissing(StateError):
    """The state file does not exist."""


class StateCorrupt(StateError):
    """The state file exists but is not valid."""


def _fresh():
    return {"version": 1, "starts": [], "resumes": [], "couriers": []}


def _num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e13


def _atomic_write_text(path, text):
    p = Path(path)
    tmp = p.with_name(f".{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _check_state(d, now=None):
    if not isinstance(d, dict) or d.get("version") != 1:
        raise StateCorrupt("bad state")
    out = _fresh()
    op = d.get("opening")                         # {normcased real folder: the time a start / resume was claimed}; optional
    if op is not None:
        if not isinstance(op, dict) or len(op) > MAX_OPENING or not all(isinstance(k, str) and 0 < len(k) <= 1000 and _num(v) for k, v in op.items()):
            raise StateCorrupt("bad state")
        out["opening"] = {k: float(v) for k, v in op.items()}
    for k in ("starts", "resumes", "couriers"):
        v = d.get(k, [] if k in ("resumes", "couriers") else None)           # "resumes" and "couriers" are newer than the first state files: optional
        if not isinstance(v, list) or not all(_num(x) for x in v):
            raise StateCorrupt("bad state")
        out[k] = [float(x) for x in v]
    loop = d.get("loop")                          # the loop guard (optional). A bad shape is CORRUPT, never "repaired": dropping a pause would un-pause
    if loop is not None:
        out["loop"] = _check_loop(loop)
    for k in ("full_until", "courier_notice"):
        v = d.get(k)
        if v is not None:
            if not _num(v):
                raise StateCorrupt("bad state")
            out[k] = float(v)
    fu = d.get("followups")                       # optional and newer than the first state files; a bad entry is dropped, never a reason to refuse
    if isinstance(fu, list):
        good = [x for x in fu if _followup_ok(x, now)]
        if good:
            out["followups"] = good[-MAX_FOLLOWUPS:]
    return out


LOOP_KEEP_S = 3600.0                             # the longest loop-guard window (core bounds window_s to this): older "seen" entries are dropped on save
MAX_LOOP_SEEN = 5000
MAX_LOOP_PAUSED = 200
_HEX_RE = re.compile(r"[0-9a-f]{32}|[0-9a-f]{64}")
LOOP_KINDS = ("send", "start")


def _check_loop(loop):
    """The loop-guard part of a state file, or StateCorrupt. seen: [time, pair id (32 hex), message hash (64 hex)]; paused: {id, sender, kind,
    target, since}. Nothing else is ever stored: no message text."""
    if not isinstance(loop, dict):
        raise StateCorrupt("bad state")
    seen, paused = loop.get("seen", []), loop.get("paused", [])
    if not isinstance(seen, list) or not isinstance(paused, list) or len(seen) > MAX_LOOP_SEEN or len(paused) > MAX_LOOP_PAUSED:
        raise StateCorrupt("bad state")
    out_seen = []
    for x in seen:
        if not (isinstance(x, list) and len(x) == 3 and _num(x[0]) and isinstance(x[1], str) and _HEX_RE.fullmatch(x[1])
                and isinstance(x[2], str) and _HEX_RE.fullmatch(x[2])):
            raise StateCorrupt("bad state")
        out_seen.append([float(x[0]), x[1], x[2]])
    out_paused = []
    for x in paused:
        if not (isinstance(x, dict) and set(x) == {"id", "sender", "kind", "target", "since"} and isinstance(x["id"], str) and _HEX_RE.fullmatch(x["id"])
                and isinstance(x["sender"], str) and len(x["sender"]) <= 40 and x["kind"] in LOOP_KINDS and isinstance(x["target"], str)
                and len(x["target"]) <= 300 and _num(x["since"])):
            raise StateCorrupt("bad state")
        out_paused.append({"id": x["id"], "sender": x["sender"], "kind": x["kind"], "target": x["target"], "since": float(x["since"])})
    return {"seen": out_seen, "paused": out_paused}


def normalise_message(body):
    """The loop guard's notion of "the same message": white space stripped and collapsed, lower case."""
    return " ".join(str(body).split()).lower()


def message_hash(body):
    """SHA-256 (hex) of the normalised message. Only this hash is ever kept on disk, never the text."""
    return hashlib.sha256(normalise_message(body).encode("utf-8", "replace")).hexdigest()


def pair_id(sender, ident):
    """The loop guard's id of a (sender, target) pair: the first 32 hex characters of SHA-256 over both. `ident` is the target session's id
    (send) or the target folder's normalised real path (start)."""
    return hashlib.sha256((str(sender) + "\0" + str(ident)).encode("utf-8", "replace")).hexdigest()[:32]


MAX_FOLLOWUPS = 50
MAX_OPENING = 200
OPEN_S = 180.0                                   # a start or resume claim blocks another start / resume in the same folder for this long
FOLLOWUP_STRS = ("rid", "action", "sid", "account", "transcript", "marker")
FOLLOWUP_MAX_WINDOW_S = 3600.0
FOLLOWUP_MAX_AGE_S = DAY_S
_FU_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_FU_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _followup_ok(x, now=None):
    """A follow-up entry is good only when its shape is exact, `rid` is a bridge id, `action` is "send", `sid` is a UUID,
    `since` / `deadline` are numbers with 0 < deadline - since <= 3600, and (given `now`) |now - since| <= 86400 (an older entry, or one from
    the future, is dropped). `source` (the result header's source value) may be empty."""
    if not (isinstance(x, dict) and set(x) == set(FOLLOWUP_STRS) | {"source", "since", "deadline"}
            and all(isinstance(x[k], str) and 0 < len(x[k]) <= 1000 for k in FOLLOWUP_STRS)
            and isinstance(x["source"], str) and len(x["source"]) <= 1000 and _num(x["since"]) and _num(x["deadline"])):
        return False
    if not _FU_ID_RE.fullmatch(x["rid"]) or x["action"] != "send" or not _FU_UUID_RE.fullmatch(x["sid"]):
        return False
    if not 0 < x["deadline"] - x["since"] <= FOLLOWUP_MAX_WINDOW_S:
        return False
    return now is None or abs(now - x["since"]) <= FOLLOWUP_MAX_AGE_S


class State:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock

    def load(self):
        """The state dict. Raises StateMissing (no file), StateCorrupt (not valid) or StateError (unreadable)."""
        try:
            with open(self.path, "rb") as f:
                raw = f.read(MAX_STATE_BYTES + 1)
        except FileNotFoundError:
            raise StateMissing("missing")
        except OSError:
            raise StateError("unreadable")
        if len(raw) > MAX_STATE_BYTES:
            raise StateCorrupt("too large")
        try:
            return _check_state(json.loads(raw.decode("utf-8")), self.clock())
        except (ValueError, RecursionError, UnicodeDecodeError):
            raise StateCorrupt("corrupt")

    def save(self, d, now):
        cut = now - HOUR_S
        d = dict(d)
        d["starts"] = [t for t in d["starts"] if t > cut]
        d["resumes"] = [t for t in d.get("resumes", []) if t > cut]
        d["couriers"] = [t for t in d.get("couriers", []) if t > cut]
        d.pop("sends", None)                              # the removed send history of an old state file
        loop = d.get("loop")
        if loop is not None:
            seen = [x for x in loop.get("seen", []) if x[0] > now - LOOP_KEEP_S][-MAX_LOOP_SEEN:]
            paused = list(loop.get("paused", []))[-MAX_LOOP_PAUSED:]
            if seen or paused:
                d["loop"] = {"seen": seen, "paused": paused}
            else:
                d.pop("loop", None)
        if d.get("full_until", 0) <= now:
            d.pop("full_until", None)
        if d.get("courier_notice", 0) <= now - DAY_S:
            d.pop("courier_notice", None)
        op = {k: v for k, v in (d.get("opening") or {}).items() if abs(now - v) < OPEN_S}      # abs(): a clock set back does not end a window early
        if op:
            d["opening"] = dict(sorted(op.items(), key=lambda kv: kv[1])[-MAX_OPENING:])
        else:
            d.pop("opening", None)
        if d.get("followups"):
            d["followups"] = [x for x in d["followups"] if _followup_ok(x, now)][-MAX_FOLLOWUPS:]
        if not d.get("followups"):
            d.pop("followups", None)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(self.path, json.dumps(d, indent=1) + "\n")
        except OSError:
            raise StateError("not writable")


LOCK_TRIES = 40                                  # about 2 s in all
LOCK_PAUSE_S = 0.05
LOCK_STALE_S = 30.0


def _locked_w(fn):
    """Like _locked, for the methods that read, change and SAVE the state: also under an exclusive lock FILE (`<state>.lock`, O_CREAT|O_EXCL,
    retried for about 2 s, a lock older than 30 s is stale and removed), so the bridge and `python -m bridge unpause` (two processes) never
    interleave. StateBusy (a StateError) when it cannot be taken."""
    def wrapper(self, *a, **k):
        with self._lock:
            with self._flock():
                return fn(self, *a, **k)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


def _locked(fn):
    """Every public Gate method runs under the Gate's re-entrant lock (the bridge shares ONE lock between its threads and its task
    handling), so the state file is never read-modified-written by two threads at once."""
    def wrapper(self, *a, **k):
        with self._lock:
            return fn(self, *a, **k)
    wrapper.__name__, wrapper.__doc__ = fn.__name__, fn.__doc__
    return wrapper


class Gate:
    """The rolling-hour limits, the opening claims, the courier notice and the follow-ups over one State file. Every method that needs the state raises
    StateError when it is unusable. The file is read fresh each time.
    `lock` is an optional shared re-entrant lock (default: its own)."""

    def __init__(self, state_path, clock=time.time, lock=None):
        self.state, self.clock = State(state_path, clock), clock
        self._lock = lock if lock is not None else threading.RLock()
        self._had_state = False                           # this process has read or written the file: a later disappearance is a loss
        self._depth = 0
        self.lock_path = Path(str(self.state.path) + ".lock")
        self.marker_path = Path(str(self.state.path) + ".paused")      # holds the NUMBER of pauses (nothing else); see loop_check

    @contextlib.contextmanager
    def _flock(self):
        if self._depth:
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
            return
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            raise StateError("not writable")
        for _ in range(LOCK_TRIES):
            try:
                os.close(os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                break
            except FileExistsError:
                try:
                    if time.time() - os.path.getmtime(self.lock_path) > LOCK_STALE_S:
                        os.unlink(self.lock_path)
                        continue
                except OSError:
                    pass
                time.sleep(LOCK_PAUSE_S)
            except OSError:
                raise StateError("not writable")
        else:
            raise StateBusy("busy")
        self._depth = 1
        try:
            yield
        finally:
            self._depth = 0
            try:
                os.unlink(self.lock_path)
            except OSError:
                pass

    def _marker_count(self):
        """The pause count the sidecar marker says there were at the last save that held a pause, or 0 (no marker, or an unreadable one counts as 1)."""
        try:
            raw = self.marker_path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            return 0
        except (OSError, ValueError):
            return 1
        return int(raw) if raw.isdigit() else 1

    def _write_marker(self, n):
        if n > 0:
            _atomic_write_text(self.marker_path, f"{n}\n")
        else:
            try:
                os.unlink(self.marker_path)
            except FileNotFoundError:
                pass

    def _load(self, now):
        try:
            d = self.state.load()
            self._had_state = True
            return d
        except StateMissing:
            if not self._had_state:
                return _fresh()                           # first use
        d = _fresh()                                      # the file vanished while we run: the rate windows count as full for an hour
        d["full_until"] = now + HOUR_S
        self._save(d, now)
        return d

    def _save(self, d, now):
        self.state.save(d, now)
        self._had_state = True
        n = len((d.get("loop") or {}).get("paused", []))
        if n:                                             # a sidecar marker: pauses existed (see loop_check: a state file that vanished is not "no pauses")
            try:
                self._write_marker(n)
            except OSError:
                raise StateError("not writable")

    @_locked
    def probe(self):
        """Raises StateError when the state is unusable (called early so a corrupt file stops the task)."""
        self._load(self.clock())

    @_locked_w
    def courier_notice_due(self, window_s):
        """True (and the time is saved in the state file) when no courier alarm was shown in the last `window_s` seconds; False when one was.
    When the state file cannot be used it says True: an alarm is better than silence."""
        now = self.clock()
        try:
            d = self._load(now)
            last = d.get("courier_notice")
            if isinstance(last, (int, float)) and 0 <= now - last < window_s:
                return False
            d["courier_notice"] = now
            self._save(d, now)
        except StateError:
            return True
        return True

    @_locked
    def followups(self):
        """The pending reply-capture follow-ups (a list of dicts, oldest first; at most MAX_FOLLOWUPS). Read only: never creates the file.
        Raises StateError when the file is unusable."""
        try:
            return list(self.state.load().get("followups", []))
        except StateMissing:
            return []

    @_locked_w
    def set_followups(self, items):
        """Replace the persisted follow-up list (at most MAX_FOLLOWUPS: the OLDEST are dropped). Raises StateError when it cannot be saved."""
        now = self.clock()
        d = self._load(now)
        d["followups"] = list(items)[-MAX_FOLLOWUPS:]
        self._save(d, now)

    @_locked
    def opening_busy(self, key):
        """True when a start or resume was claimed for this folder key (normcase(realpath(folder))) less than OPEN_S seconds ago (abs(): a clock
        set back does not end the window early). Read only: never creates the file. Raises StateError when the file is unusable."""
        now = self.clock()
        try:
            t = self.state.load().get("opening", {}).get(str(key))
        except StateMissing:
            return False
        return t is not None and abs(now - t) < OPEN_S

    @_locked_w
    def claim_opening(self, key):
        """Write the opening record for this folder key BEFORE a launch. False (nothing written) when a younger record exists, True when it was
        written. Raises StateError when it cannot be written (the caller then launches nothing)."""
        now = self.clock()
        d = self._load(now)
        t = d.get("opening", {}).get(str(key))
        if t is not None and abs(now - t) < OPEN_S:
            return False
        d.setdefault("opening", {})[str(key)] = now
        self._save(d, now)
        return True

    @_locked_w
    def take_slot(self, kind, limit):
        """None when a slot was taken (and saved), else a fixed refusal text. kind: "starts", "resumes" or "couriers"."""
        now = self.clock()
        d = self._load(now)
        if now < d.get("full_until", 0):
            return f"{kind[:-1]} limit reached (the state file was lost; the limits count as full for an hour)"
        recent = [x for x in d[kind] if x > now - HOUR_S]
        if len(recent) >= limit:
            return f"{kind[:-1]} limit reached ({limit} per hour)"
        d[kind].append(now)
        self._save(d, now)
        return None

    @_locked_w
    def slot_free_in(self, kind, limit):
        """Seconds until a slot of this kind is free again: 0 when one is free now, None when that cannot be said (the state file was lost and
        the limits count as full for an hour). Nothing is taken or saved. Raises StateError when the state file is unusable."""
        now = self.clock()
        d = self._load(now)
        if now < d.get("full_until", 0):
            return None
        recent = sorted(x for x in d[kind] if x > now - HOUR_S)
        if len(recent) < limit:
            return 0
        return max(0.0, recent[len(recent) - limit] + HOUR_S - now)      # when the oldest slot that still blocks leaves the rolling hour

    # -------------------------------------------------------------- the loop guard
    @_locked_w
    def loop_check(self, sender, ident, kind, label, body, repeats, window_s, record=True):
        """The loop guard for ONE send or start task of the pair (sender, ident). Returns "paused" (this pair is already paused: nothing is
        recorded), "tripped" (this task is the repeats+1-th identical message of the pair within `window_s` seconds: the pair is now paused
        and the paused record is saved) or "ok" (the message is recorded and may go on). Only the SHA-256 of the normalised body and a hash of
        the pair are kept; `label` (a folder path and a short session id, never task text) is kept for `python -m bridge unpause --list`.
        Raises StateError when the state file is unusable (the caller refuses the task)."""
        now = self.clock()
        d = self._load(now)
        loop = d.setdefault("loop", {"seen": [], "paused": []})
        if len(loop["paused"]) < self._marker_count():
            return "lost"                                   # pauses existed and the state file lost them: fail CLOSED for every pair until `unpause all`
        pid, mh = pair_id(sender, ident), message_hash(body)
        if any(p["id"] == pid for p in loop["paused"]):
            return "paused"
        if not record:                                      # a task the bridge itself retries (it waited for a courier slot): it was counted
            return "ok"                                     # when it first arrived; a pause made meanwhile still stops it (above)
        cut = now - window_s
        same = [x for x in loop["seen"] if x[1] == pid and x[2] == mh and x[0] > cut]
        if len(same) >= repeats:
            loop["paused"].append({"id": pid, "sender": str(sender)[:40], "kind": kind if kind in LOOP_KINDS else "send",
                                   "target": " ".join(str(label).split())[:300], "since": now})
            self._save(d, now)
            return "tripped"
        loop["seen"].append([now, pid, mh])
        self._save(d, now)
        return "ok"

    @_locked
    def loop_pauses(self):
        """The paused pairs, oldest first (a list of dicts: id, sender, kind, target, since). Read only. StateError when the file is unusable."""
        try:
            d = self.state.load()
        except StateMissing:
            return []
        return sorted(d.get("loop", {}).get("paused", []), key=lambda p: p["since"])

    @_locked_w
    def loop_clear(self, which):
        """Clear paused pairs: `which` is "all" or the 1-based number from loop_pauses(). The cleared pair's "seen" entries go too, so it starts
        fresh. Returns how many were cleared. ONLY `python -m bridge unpause` calls this: no task action does. StateError when unusable."""
        now = self.clock()
        try:
            d = self.state.load()
        except StateMissing:
            d = None
        if which == "all":                                  # `unpause all` also resets a lost state: the marker goes whatever the file says
            lost = self._marker_count()
            self._write_marker(0)
            n = len(((d or {}).get("loop") or {}).get("paused", []))
            if d is None or not n:
                return max(n, lost)
        if d is None:
            return 0
        loop = d.get("loop")
        if not loop or not loop["paused"]:
            return 0
        ordered = sorted(loop["paused"], key=lambda p: p["since"])
        if which == "all":
            drop = {p["id"] for p in ordered}
        elif isinstance(which, int) and not isinstance(which, bool) and 1 <= which <= len(ordered):
            drop = {ordered[which - 1]["id"]}
        else:
            return 0
        loop["paused"] = [p for p in loop["paused"] if p["id"] not in drop]
        loop["seen"] = [x for x in loop["seen"] if x[1] not in drop]
        self._save(d, now)
        self._write_marker(len(loop["paused"]))
        return len(drop)
