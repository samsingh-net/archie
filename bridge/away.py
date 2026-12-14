"""Away mode: one flag file, logs/bridge-away.json, that the park hook reads (safety/park-hook/).

    {"on": true, "until": <epoch>, "set_by": "owner-cli" | "<sender>", "set_at": <epoch>}

While it is on and not expired, the park hook records an on-screen question or permission prompt and DENIES the call (it never approves
anything), so a session carries on instead of freezing in a dialog while the owner is away. The bridge only writes this flag; it cannot tell
whether the hook is installed. `python -m bridge away on [--hours N]` / `off` / `status`, or a task `action: away`. Default 10 hours, at
most 24. An expired or unreadable flag means "not away"."""
import json
import math
import os
import re
import time
from pathlib import Path

from bridge.mailbox import iso

from . import start as start_mod

FLAG = "bridge-away.json"
DEFAULT_HOURS = 10.0
MAX_HOURS = 24.0
CLI_SETTER = "owner-cli"
MAX_FLAG_BYTES = 4096
HOURS_RE = re.compile(r"\d{1,2}(?:\.\d{1,3})?")
STATE_TEXT = "state must be on or off"
HOURS_TEXT = "hours must be a number above 0 and at most 24"
HOURS_OFF_TEXT = "hours only goes with state on"
HOOK_NOTE = ("Only the park hook acts on this flag: while it is on, the hook parks questions and permission prompts of sessions instead of showing "
             "them, and denies them (it never approves anything). The bridge cannot tell whether the park hook is installed; if it is not, "
             "nothing changes.")


def flag_path(logs_dir=None):
    return (Path(logs_dir) if logs_dir else Path(__file__).resolve().parent.parent / "logs") / FLAG


def read(logs_dir=None):
    """The flag as a dict {"on", "until", "set_by", "set_at"} when it is a well-formed ON flag, else None (also when it is unreadable)."""
    try:
        path = flag_path(logs_dir)
        if path.stat().st_size > MAX_FLAG_BYTES:
            return None
        d = json.loads(path.read_text(encoding="utf-8"))
        until = d.get("until") if isinstance(d, dict) else None
        set_at = d.get("set_at")
        for v in (until, set_at):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return None
        if d.get("on") is not True or not 0 < until - set_at <= MAX_HOURS * 3600 + 60:      # a flag that claims more than 24 h is not ours
            return None
        return d
    except Exception:
        return None


def is_away(now, logs_dir=None):
    """True while the flag is on and not expired. Expired, off, missing or unreadable: False."""
    return _active(read(logs_dir), now)


def _active(d, now):
    """A flag from read() counts only when it is not expired, was not set in the future and does not run more than 24 hours from now."""
    return bool(d) and now < d["until"] and d["set_at"] <= now + 60 and d["until"] - now <= MAX_HOURS * 3600 + 60


def check_hours(raw):
    """A float number of hours, or ValueError. None gives the default."""
    if raw is None:
        return DEFAULT_HOURS
    if isinstance(raw, str):
        if not HOURS_RE.fullmatch(raw.strip()):
            raise ValueError(HOURS_TEXT)
        raw = float(raw)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw <= 0 or raw > MAX_HOURS:
        raise ValueError(HOURS_TEXT)
    return float(raw)


def write(on, hours, set_by, now, logs_dir=None):
    """Write the flag atomically (a temp file, then a rename). Returns the `until` epoch (0 for off). Raises OSError."""
    path = flag_path(logs_dir)
    until = now + hours * 3600 if on else 0
    data = {"on": bool(on), "until": until, "set_by": str(set_by)[:40], "set_at": now}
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
    return until


def parse(cfg, meta, body):
    state = meta.get("state", "")
    if state not in ("on", "off"):
        raise start_mod.ActionError(STATE_TEXT)
    if "hours" in meta and state == "off":
        raise start_mod.ActionError(HOURS_OFF_TEXT)
    try:
        hours = check_hours(meta["hours"]) if "hours" in meta else DEFAULT_HOURS
    except ValueError:
        raise start_mod.ActionError(HOURS_TEXT) from None
    return {"state": state, "hours": hours}


def _when(until):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(until))


def run(bridge, rid, now, meta, body, params):
    on = params["state"] == "on"
    try:
        until = write(on, params["hours"], meta.get("from", "") or "task", now, bridge.logs_dir)
    except OSError:
        return "failed", "Failed: the away flag could not be written."
    if not on:
        return "done", "Away mode is off. " + HOOK_NOTE
    return "done", f"Away mode is on until {_when(until)} ({params['hours']:g} hours). " + HOOK_NOTE


def status_lines(now, logs_dir=None):
    """One line when away mode is on, else []."""
    d = read(logs_dir)
    if not _active(d, now):
        return []
    from . import status as status_mod
    try:
        until = iso(d["until"])
    except Exception:
        until = "an unreadable time"
    return [f"Away mode: on until {until} (set by {status_mod._word(d.get('set_by', ''), 30)})"]


def cli(args, out=print, logs_dir=None, clock=None):
    """`python -m bridge away on|off|status [--hours N]`. Exit code 0 on success, 1 on a bad value or a write error."""
    now = (clock or time.time)()
    if args.state == "status":
        try:
            lines = status_lines(now, logs_dir)
        except Exception:
            lines = []
        out(lines[0] if lines else "Away mode: off")
        return 0
    if args.state == "off" and args.hours is not None:
        out(HOURS_OFF_TEXT)
        return 1
    try:
        hours = check_hours(args.hours)
    except ValueError as e:
        out(str(e))
        return 1
    try:
        until = write(args.state == "on", hours, CLI_SETTER, now, logs_dir)
    except OSError:
        out("The away flag could not be written.")
        return 1
    out("Away mode is off." if args.state == "off" else f"Away mode is on until {_when(until)} ({hours:g} hours).")
    out(HOOK_NOTE)
    return 0
