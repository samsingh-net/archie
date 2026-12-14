"""Archie Bridge: the inbox loop. Task files from the allowed senders (ALLOWED_SENDERS; vault queue folder) -> result files (vault results folder).

An action runs only when `enabled` and its flag under `actions` are true in config/bridge.json (everything false by default). None of them
needs a passphrase. `status` needs nothing. `start` and `send` need the ORIGIN rule instead: the task file
must have been written on this PC, which the bridge checks with the vault's git (the file's path is ignored by the vault repo and the file is
not tracked: see bridge.origin and Bridge._check_origin). Order for one task: parse -> action on -> origin check (start and send) -> state
usable -> rate limit -> action (send: the lane decides what happens).

One re-entrant lock (`Bridge._lock`) guards the shared state (the limits/state file through the Gate, logging). Task handling never holds it
while a child process runs.

A task file is data: nothing from it is executed, passed to a shell, used as a path to read or used to build a command. Everything written to the
vault goes through bridge.redact.clean. Task files are never deleted: they are moved to the done folder."""
import collections
import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from pathlib import Path

from bridge.mailbox import PathProblem, TaskError, hash_id, has_private, inside, iso, parse_task_text

from . import answer as answer_mod
from . import autopilot as autopilot_mod
from . import away as away_mod
from . import followup as followup_mod
from . import job as job_mod
from . import limits
from . import notify as notify_mod
from . import origin as origin_mod
from . import procs
from . import send as send_mod
from . import start as start_mod
from . import status as status_mod
from .redact import clean

REPO = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO / "config" / "bridge.json"
LOCK_PATH = REPO / "logs" / "bridge.lock"
LOGS_DIR = REPO / "logs"
STATE_PATH = LOGS_DIR / "bridge-state.json"
GATEWAY_CONFIG = REPO / "config" / "gateway.json"

ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SHAPE_RE = re.compile(r"[A-Za-z0-9 ._:\-\[\]]{1,80}")
# A `target` is a session name, a session id, a folder path or a folder's last part (send), or the new session's name (start: NAME_RE decides);
# it is only ever COMPARED as a string, never opened. Parentheses (a session name with a status label), `&`, `'` and path separators are allowed.
TARGET_SHAPE_RE = send_mod.TARGET_RE
ACTIONS = ("status", "status-digest", "start", "send", "answer", "away", "job", "job-stop")
READ_ONLY_ACTIONS = ("status", "status-digest")     # no origin check, no sender, nothing launched, queued or sent; only the result file is written
STATUSES = ("in-progress", "done", "failed", "needs-owner")
FINAL = ("done", "failed", "needs-owner")
RESULT_FROM = "pc-archie-bridge"
ALLOWED_SENDERS = ("chat-archie", "discord-archie", "scout")      # a task file's `from`: exactly one of these; the same names as procs.SENDERS (a test checks it)
# A task from Discord Archie that STARTS a new session needs a click from the owner first. The bridge cannot see a click, so it insists
# on a file name that the Discord session's permission rules put behind a prompt (ask rule on `pc-archie/start-*`): exactly start-<id>.md,
# lower case. Any other name: needs-owner, nothing started. (A `send` from Discord Archie and every chat Archie task are not affected.)
DISCORD_SENDER = "discord-archie"
DISCORD_START_NAME_RE = re.compile(r"start-[A-Za-z0-9_-]{1,58}\.md")
DISCORD_START_NAME = ("a start task from Discord Archie must be a file named start-ID.md (lower case) in the queue folder; writing that name asks "
                      "the owner first. Nothing was started")
# Verify section: a start or send task should end with a line `Verify:`. A task without
# one still runs and its result gets one fixed extra line. The bridge only looks for the line; it never judges what it says.
VERIFY_RE = re.compile(r"(?mi)^[ \t]*verify:")
NOTE_NO_VERIFY = "Note: this task has no Verify section, so the session was not told how to prove the work is done."
PATH_KEYS = ("queue_dir", "done_dir", "results_dir", "log_dir")
HOUR_S = 3600.0

# The SAFE defaults: nothing is on until the owner switches it on in config/bridge.json.
DEFAULTS = {
    "enabled": False,
    "actions": {"status": False, "status-digest": False, "start": False, "send": False, "answer": False, "away": False, "job": False,
                "job-stop": False},
    "vault": "C:\\Users\\alex\\Claude\\Demo-Vault",
    "queue_dir": "Archie/queue/pc-archie",
    "done_dir": "Archie/queue/done",
    "results_dir": "Archie/results",
    "log_dir": "Archie/log",
    "poll_s": 20.0, "settle_s": 2.0, "max_file_bytes": 20000, "max_body_chars": 4000, "max_per_poll": 5, "max_per_hour": 60,
    "accounts": [{"name": "main", "dir": "C:\\Users\\alex\\.claude"}, {"name": "spare", "dir": "C:\\Users\\alex\\.claude-spare"}],
    "folder_allowlist": ["D:\\Agents", "C:\\Users\\alex\\sample-app-data", "C:\\Users\\alex\\Claude\\Demo-Vault"],
    "ignore_cwd_contains": [".claude-mem", "\\AppData\\", "\\.ssh", "\\.aws", "\\.azure", "\\.gnupg", "\\.kube", "\\.docker", "\\.config\\gh"],
    "recent_hours": 48.0, "max_sessions": 40, "report_chars": 1500,
    # status: `live_lines` = how many lines of a finished command's output the full report shows per running session (0 = no live state at all);
    # `real_paths` = show the real home folder (forward slashes) in status results instead of `<home>`. Off unless the owner turns it on.
    "live_lines": 20, "real_paths": False,
    "claude_exe": "C:\\Users\\alex\\.local\\bin\\claude.exe",
    "start": {"models": ["sonnet", "opus", "haiku", "fable"], "efforts": ["low", "medium", "high"], "default_model": "sonnet",
              "default_effort": "medium", "max_per_hour": 2, "max_working": 3, "wt": "C:\\Users\\alex\\AppData\\Local\\Microsoft\\WindowsApps\\wt.exe",
              "permission_mode": "auto", "deny_exact": ["D:\\Agents"], "deny_inside": ["D:\\Agents\\archie-bridge"],
              "create_under": []},     # a start task may create a NEW folder directly inside one of these (start.new_folder); none by default
    "send": {"timeout_s": 600, "reply_chars": 4000, "registry": "Archie/sessions.md",
             "headless": False, "cli_versions_ok": ["2.1.330"], "resume": False, "max_resumes_per_hour": 4,
             "resume_mode": "restore", "courier": False, "auto_verify_cli": False, "courier_model": "haiku", "courier_timeout_s": 120, "courier_confirm_s": 20,
             "max_couriers_per_hour": 12, "courier_dir": None, "followup_s": 900,
             # When the courier limit is full, a send waits in the queue and the bridge runs it again when a slot is free, for at most this
             # many seconds in all (then the queue lane, as before). 0 = never wait (the queue lane at once).
             "courier_wait_max_s": 7200},
    # The git executable of the origin check: an absolute path to git.exe, or "git", searched on the absolute PATH entries outside the repo,
    # the vault and the current folder. (An old config's `auth` section is ignored.)
    "origin": {"git": "git"},
    # The loop guard for `send` and `start`: the same message (SHA-256 of the normalised body) more than `repeats` times within `window_s`
    # seconds to the same (sender, target) pair pauses that pair until the owner clears it. It cannot be switched off: a bad value is the default.
    "loop_guard": {"repeats": 3, "window_s": 600},
    # Headless overnight jobs (bridge.job): every value is checked by job.normalise; a bad value is the safe default.
    "job": job_mod.DEFAULTS,
}
LOOP_BOUNDS = {"repeats": (1, 20), "window_s": (30, 3600)}
FOLLOWUP_RANGE = (60, 3600)
COURIER_WAIT_RANGE = (60, 86400)
WAIT_TEXT = ("Waiting: the courier limit is reached ({limit} per hour). Nothing was delivered yet. The task stays in the queue and the bridge "
             "tries it again by itself at about {when} (PC time); nobody has to send it again.")
# The closed set for start.permission_mode ("default" and "manual" are the same mode: launch passes manual). "auto" is the code default.
# dontAsk and bypassPermissions are never accepted.
PERMISSION_MODES = ("auto", "default", "manual", "plan", "acceptEdits")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}")
_SUB_NUMS = {  # section: key: (low, high)  (all integers)
    "start": {"max_per_hour": (1, 100), "max_working": (1, 100)},
    "send": {"timeout_s": (5, 7200), "reply_chars": (50, 20000),
             "max_resumes_per_hour": (1, 100), "max_couriers_per_hour": (1, 100), "courier_timeout_s": (30, 300), "courier_confirm_s": (0, 120)},
}
_NUMS = {  # key: (low, high, integer)
    "poll_s": (0.2, 3600, False), "settle_s": (0, 600, False), "max_file_bytes": (100, 200000, True),
    "max_body_chars": (1, 20000, True), "max_per_poll": (1, 100, True), "max_per_hour": (1, 1000, True),
    "recent_hours": (1, 720, False), "max_sessions": (1, 200, True), "report_chars": (50, 10000, True),
    "live_lines": (0, 50, True),
}


SCAN_BYTES = 1024 * 1024                    # a queue file is read up to its first 1 MB (a task file is far smaller: max_file_bytes)
GIT_TIMEOUT_S = 20                          # per git call; 5 s was too short on a saturated PC
GIT_TRIES = 2                               # a call that gives NO answer (launch error, timeout) is asked once more; an answer is never re-asked
MOVE_TRIES = 5                              # a move to done/ that meets a sharing violation is retried this many times ...
MOVE_PAUSE_S = (0.1, 0.2, 0.4, 0.6)         # ... with these pauses in between (about 1.3 s in all)
STRAY_MIN_AGE_S = 60.0                      # a file that is not a task is moved only when it is at least this old
STRAY_NEVER_NAMES = frozenset((".gitkeep", "desktop.ini", "thumbs.db"))
STRAY_NEVER_SUFFIXES = (".tmp", ".part", ".crdownload", "~")
_sleep = time.sleep
FIXED_STATE = ("the bridge state file is unreadable or not writable; start and send are refused until the owner checks logs/bridge-state.json")
FAIL_CHANGED = "the task file changed while it was being filed; send it again"
FIXED_FAILS = (f"Failed: {FAIL_CHANGED}.",)
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL", "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"}
_ABS = re.compile(r"[A-Za-z]:[\\/]")


_GIT_PRE = ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "core.hooksPath=NUL"]
# (1) `check-ignore` refuses `--literal-pathspecs` (exit 128), so no question uses it. (2) The "tracked" question
# ignores letter case and takes the path literally (`--icase-pathspecs --noglob-pathspecs`): on Windows a pull writes a file whose path differs
# from the folder on disk only in case INTO that folder, and a case-sensitive question would then call it untracked.
_GIT_TRACKED_PRE = ["--icase-pathspecs", "--noglob-pathspecs"]
OBJECT_FORMATS = {"sha1": hashlib.sha1, "sha256": hashlib.sha256}
_BATCH_LINE = re.compile(r"(?:blob|tree|commit|tag) \d+")


def git_argv(git, vault, rel):
    """The git command line of the "is it tracked" question (fixed; only `git`, `vault` and the relative queue path vary): exit 0 = tracked,
    1 = not tracked, anything else = no answer. Letter case is ignored and the path is taken literally."""
    return [git] + _GIT_TRACKED_PRE + _GIT_PRE + ["-C", vault, "ls-files", "--error-unmatch", "--", rel]


def git_ignore_argv(git, vault, rel):
    """The git command line of the "is it ignored" question: exit 0 = ignored, 1 = not ignored, anything else = no answer."""
    return [git] + _GIT_PRE + ["-C", vault, "check-ignore", "-q", "--", rel]


def git_format_argv(git, vault):
    """The git command line that asks for the repo's object format (prints sha1 or sha256)."""
    return [git] + _GIT_PRE + ["-C", vault, "rev-parse", "--show-object-format"]


def git_known_argv(git, vault):
    """The git command line of the "does the repo already hold this content" question: object ids on stdin, one per line; one line per id
    comes back, `<id> missing` or `<id> <type> <size>`."""
    return [git] + _GIT_PRE + ["-C", vault, "cat-file", "--batch-check"]


def blob_ids(data, fmt):
    """The git blob ids this content can have in a repo of object format `fmt`: as it is, and with CRLF line ends stored as LF (what a
    repo with autocrlf or `text` attributes keeps). Unique, in that order."""
    h = OBJECT_FORMATS[fmt]
    out = []
    for d in (data, data.replace(b"\r\n", b"\n")):
        i = h(b"blob %d\0" % len(d) + d).hexdigest()
        if i not in out:
            out.append(i)
    return out


def _is_abs(p):
    return bool(p) and os.path.isabs(p) and (os.name != "nt" or _ABS.match(p) is not None)


def read_scan(path):
    """The first SCAN_BYTES of a regular file, or None when it cannot be read."""
    if _regular(path) is None:
        return None
    try:
        with open(path, "rb") as f:
            return f.read(SCAN_BYTES)
    except OSError:
        return None


class BridgeDisabled(Exception):
    """The bridge is switched off in config; it will not poll."""


# ------------------------------------------------------------------------------------------------------------------ config
def _copy_default(k):
    return json.loads(json.dumps(DEFAULTS[k]))


def _strlist(v):
    return [x for x in v if isinstance(x, str) and x.strip()] if isinstance(v, list) else None


def normalise(raw):
    """A full, safe config from whatever was read: a bad or missing value falls back to the safe default."""
    raw = raw if isinstance(raw, dict) else {}
    cfg = {k: _copy_default(k) for k in DEFAULTS}
    if isinstance(raw.get("enabled"), bool):
        cfg["enabled"] = raw["enabled"]
    if isinstance(raw.get("real_paths"), bool):
        cfg["real_paths"] = raw["real_paths"]
    acts = raw.get("actions")
    if isinstance(acts, dict):
        for a in ACTIONS:
            if isinstance(acts.get(a), bool):
                cfg["actions"][a] = acts[a]
    for k in ("vault",) + PATH_KEYS:
        if isinstance(raw.get(k), str) and raw[k].strip():
            cfg[k] = raw[k].strip()
    for k, (lo, hi, integer) in _NUMS.items():
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and lo <= v <= hi:
            cfg[k] = int(v) if integer else float(v)
    accts = raw.get("accounts")
    if isinstance(accts, list):
        good = [{"name": a["name"], "dir": a["dir"].strip()} for a in accts
                if isinstance(a, dict) and isinstance(a.get("name"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,20}", a["name"])
                and isinstance(a.get("dir"), str) and a["dir"].strip() and not has_private(a["dir"].replace("\\", "/"))]
        if good:
            cfg["accounts"] = good
    for k in ("folder_allowlist", "ignore_cwd_contains"):
        lst = _strlist(raw.get(k))
        if lst is not None:
            cfg[k] = [x.strip() for x in lst]
    if isinstance(raw.get("claude_exe"), str) and raw["claude_exe"].strip():
        cfg["claude_exe"] = raw["claude_exe"].strip()
    for sec, nums in _SUB_NUMS.items():
        sub = raw.get(sec)
        if not isinstance(sub, dict):
            continue
        for k, (lo, hi) in nums.items():
            v = sub.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
                cfg[sec][k] = v
    st = raw.get("start")
    if isinstance(st, dict):
        for k in ("models", "efforts"):
            v = st.get(k)
            good = [x.strip() for x in v if isinstance(x, str) and _WORD_RE.fullmatch(x.strip())] if isinstance(v, list) else []
            if good:
                cfg["start"][k] = good
        for k, key in (("default_model", "models"), ("default_effort", "efforts")):
            if isinstance(st.get(k), str) and st[k].strip() in cfg["start"][key]:
                cfg["start"][k] = st[k].strip()
        if isinstance(st.get("wt"), str) and st["wt"].strip():
            cfg["start"]["wt"] = st["wt"].strip()
        if "permission_mode" in st:                      # a value outside the closed set never becomes auto: it falls back to manual
            v = st["permission_mode"]
            cfg["start"]["permission_mode"] = v if isinstance(v, str) and v in PERMISSION_MODES else "default"
        for k in ("deny_exact", "deny_inside", "create_under"):
            lst = _strlist(st.get(k))
            if lst is not None:
                cfg["start"][k] = [x.strip() for x in lst if k != "create_under" or re.match(r"[A-Za-z]:[\\/]", x.strip())]
    for k, key in (("default_model", "models"), ("default_effort", "efforts")):
        if cfg["start"][k] not in cfg["start"][key]:
            cfg["start"][k] = cfg["start"][key][0]
    sd = raw.get("send")
    if isinstance(sd, dict) and isinstance(sd.get("headless"), bool):
        cfg["send"]["headless"] = sd["headless"]
    if isinstance(sd, dict) and isinstance(sd.get("resume"), bool):          # the resume lane (a visible window); code default false
        cfg["send"]["resume"] = sd["resume"]
    if isinstance(sd, dict) and isinstance(sd.get("courier"), bool):          # the courier lane (an OPEN session); code default false
        cfg["send"]["courier"] = sd["courier"]
    if isinstance(sd, dict) and isinstance(sd.get("auto_verify_cli"), bool):  # accept a newer claude.exe when --help lists every flag; code default false
        cfg["send"]["auto_verify_cli"] = sd["auto_verify_cli"]
    if isinstance(sd, dict):                                  # reply capture window in seconds: 60 to 3600, or 0 = follow-ups off; anything else stays 900
        v = sd.get("followup_s")
        if isinstance(v, int) and not isinstance(v, bool) and (v == 0 or FOLLOWUP_RANGE[0] <= v <= FOLLOWUP_RANGE[1]):
            cfg["send"]["followup_s"] = v
        v = sd.get("courier_wait_max_s")                      # 0 = never wait, or 60 s to 24 h; anything else stays 7200
        if isinstance(v, int) and not isinstance(v, bool) and (v == 0 or COURIER_WAIT_RANGE[0] <= v <= COURIER_WAIT_RANGE[1]):
            cfg["send"]["courier_wait_max_s"] = v
    if isinstance(sd, dict) and sd.get("courier_model") in send_mod.COURIER_MODELS:      # closed set; anything else stays "haiku"
        cfg["send"]["courier_model"] = sd["courier_model"]
    if isinstance(sd, dict) and isinstance(sd.get("courier_dir"), str) and sd["courier_dir"].strip() and os.path.isabs(sd["courier_dir"].strip()):
        cfg["send"]["courier_dir"] = sd["courier_dir"].strip()           # the courier's neutral working folder; None = %LOCALAPPDATA%\ArchieBridgeCourier
    if isinstance(sd, dict) and sd.get("resume_mode") == "manual":          # the closed set restore / manual; anything else is "restore" (the code default)
        cfg["send"]["resume_mode"] = "manual"
    if isinstance(sd, dict) and isinstance(sd.get("cli_versions_ok"), list):      # exact version strings; anything else in the list is dropped (an empty list: no headless turn)
        cfg["send"]["cli_versions_ok"] = list(dict.fromkeys(x.strip() for x in sd["cli_versions_ok"]
                                                            if isinstance(x, str) and re.fullmatch(r"\s*\d+(?:\.\d+){1,3}\s*", x)))
    if isinstance(sd, dict) and isinstance(sd.get("registry"), str):
        rp = [x for x in re.split(r"[\\/]+", sd["registry"].strip()) if x]
        if rp and ".." not in rp and not has_private(sd["registry"].replace("\\", "/")) and not os.path.isabs(sd["registry"]) \
                and not re.match(r"[A-Za-z]:", sd["registry"].strip()):
            cfg["send"]["registry"] = "/".join(rp)
    lg = raw.get("loop_guard")
    if isinstance(lg, dict):                                  # integers inside the bounds only; anything else keeps the default (the guard is never off)
        for k, (lo, hi) in LOOP_BOUNDS.items():
            v = lg.get(k)
            if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
                cfg["loop_guard"][k] = v
    cfg["job"] = job_mod.normalise(raw.get("job"))
    og = raw.get("origin")
    if isinstance(og, dict) and isinstance(og.get("git"), str) and og["git"].strip():
        cfg["origin"]["git"] = og["git"].strip()
    return cfg


def load_config(path=None):
    """(config, note). A missing or unreadable file gives the safe defaults (everything off) and a note saying so."""
    p = Path(path) if path else DEFAULT_CONFIG
    try:
        with open(p, "r", encoding="utf-8") as f:
            return normalise(json.load(f)), f"config read from {p.name}"
    except (OSError, ValueError):
        return normalise({}), f"config {p.name} missing or unreadable: using the safe defaults (everything off)"


def mailbox_enabled(path=None):
    """(on, note): is `mailbox.enabled` true in config/gateway.json? The gateway mailbox uses the same queue and results folders as the
    bridge, so the bridge refuses to run while it is on. The file is read as plain JSON (it holds no secrets); a missing or unreadable
    file counts as off."""
    p = Path(path) if path else GATEWAY_CONFIG
    try:
        with open(p, "r", encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError, RecursionError):
        return False, f"{p.name} missing or unreadable: counts as mailbox off"
    mb = d.get("mailbox") if isinstance(d, dict) else None
    on = isinstance(mb, dict) and mb.get("enabled") is True
    return on, f"gateway mailbox is {'ON' if on else 'off'} in {p.name}"


# ------------------------------------------------------------------------------------------------------------------ paths
def resolve_paths(cfg):
    """dict vault/queue/done/results/log as REAL paths, or PathProblem. Same rules as bridge.mailbox.resolve_dirs, for four folders:
    plain relative folder paths ('..' and Private refused), resolving inside the real vault, no one of them is, contains or sits inside another."""
    vault = os.path.realpath(cfg["vault"])
    if has_private(vault):
        raise PathProblem("the vault path contains a Private folder")
    if not os.path.isdir(vault):
        raise PathProblem(f"vault folder not found: {vault}")
    real = {}
    for key in PATH_KEYS:
        rel = Path(str(cfg[key]))
        if rel.is_absolute() or rel.drive or ".." in rel.parts or has_private(rel):
            raise PathProblem(f"{key} must be a plain folder path below the vault (no '..', no Private)")
        r = os.path.realpath(os.path.join(vault, *rel.parts))
        if not inside(r, vault):
            raise PathProblem(f"{key} resolves outside the vault (symlink or junction)")
        if has_private(os.path.relpath(r, vault)):
            raise PathProblem(f"{key} resolves into a Private folder")
        real[key] = r
    for i, a in enumerate(PATH_KEYS):
        for b in PATH_KEYS[i + 1:]:
            if os.path.normcase(real[a]) == os.path.normcase(real[b]) or inside(real[a], real[b]) or inside(real[b], real[a]):
                raise PathProblem(f"{a} and {b} must be separate folders: one may not be, contain or sit inside the other")
    return {"vault": vault, "queue": real["queue_dir"], "done": real["done_dir"], "results": real["results_dir"], "log": real["log_dir"]}


def ensure_dirs(cfg):
    """Validate, create the four bridge folders if missing (only those), validate again (a junction could have appeared). Returns the paths."""
    paths = resolve_paths(cfg)
    for k in ("queue", "done", "results", "log"):
        os.makedirs(paths[k], exist_ok=True)
    return resolve_paths(cfg)


# ------------------------------------------------------------------------------------------------------------------ files
def _regular(path):
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
        return None
    return st


def read_header(path):
    """Frontmatter dict of an existing result file (first 4 KB), {} when unreadable, None when there is no such file."""
    if not os.path.lexists(path):
        return None
    if os.path.islink(path) or _regular(path) is None:
        return {}
    try:
        with open(path, "rb") as f:
            head = f.read(4096).decode("utf-8", errors="replace")
    except OSError:
        return {}
    lines = head.splitlines()
    meta = {}
    if not lines or lines[0].strip() != "---":
        return meta
    for ln in lines[1:]:
        if ln.strip() == "---":
            break
        k, sep, v = ln.partition(":")
        if sep:
            meta[k.strip().lower()] = v.strip()
    return meta


def write_result(results_dir, rid, status, action, body, now, source="", note="", already_clean=False):
    """Atomic: temp file in the same folder, then os.replace. A symlink destination is refused; the path must stay inside results_dir.
    `note` is a constant sentence of the bridge's own, added after the cleaned body. `already_clean` (the follow-up rewrite only): the body is
    text the bridge already cleaned once (a result file it wrote earlier plus a part it cleaned itself), so it is not cleaned a second time."""
    if not ID_RE.fullmatch(rid):
        raise ValueError("bad result id")
    if status not in STATUSES:
        raise ValueError("bad result status")
    d = Path(results_dir)
    dest = d / f"{rid}.md"
    if os.path.islink(dest) or not inside(dest, d):
        raise OSError("the result path is a symlink or leaves the results folder")
    head = f"---\nid: {rid}\nstatus: {status}\naction: {action}\nupdated: {iso(now)}\nfrom: {RESULT_FROM}\n"
    if source:
        head += f"source: {source}\n"
    text = head + "---\n\n" + (str(body) if already_clean else fixed_or_clean(body)).strip() + (("\n\n" + note) if note else "") + "\n"
    tmp = d / f".{rid}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(12):                # a reader (a notes app, a sync job) may hold the old result open for a moment:
            try:                                 # Windows then refuses the replace with "access denied"
                os.replace(tmp, dest)
                break
            except PermissionError:
                if attempt == 11:
                    raise
                time.sleep(0.25)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


HOME_MARK = "<home>"


def unmask_home(text, environ=None):
    """`<home>` (the mark the redactor writes for the user profile folder) back to the real folder, with forward slashes, so a path or a
    command in a status result can be pasted as it is. Used only for the read-only actions and only when `real_paths` is true. Text that is
    not a usable absolute profile path leaves the mark alone."""
    env = os.environ if environ is None else environ
    home = next((v for k, v in env.items() if k.upper() == "USERPROFILE" and isinstance(v, str)), "").strip()
    if not re.fullmatch(r"[A-Za-z]:[\\/][^<>\"|?*\r\n]{1,200}", home):
        return text
    return str(text).replace(HOME_MARK, home.replace("\\", "/").rstrip("/"))


def fixed_or_clean(text):
    """`clean(text)`, except for the bridge's own fixed sentences (FIXED_FAILS), which are passed through unchanged."""
    return text if text in FIXED_FAILS else clean(text)


def _source(name, data):
    h = hashlib.sha1(name.encode("utf-8", "replace") + b"\0" + (data if data is not None else b"\xff-unreadable")).hexdigest()
    return h[:12]


def lacks_verify(action, body):
    """True for a start or send task whose body has no line starting with `Verify:` (any letter case, indented or not). Never a reason to refuse."""
    return action in ("start", "send") and not VERIFY_RE.search(str(body))


def insert_before_tail(text, sentence):
    """`text` with one fixed `sentence` as its own paragraph ABOVE the follow-up waiting line and the status tail (`Session status: ...` and the
    ETA line stay last: the reply-capture reader finds them by their place at the end of the result), or at the end when there is no tail."""
    text = str(text).rstrip("\n")
    m = followup_mod.TAIL_RE.search(text)
    head, tail = (text[:m.start()], text[m.start():]) if m else (text, "")
    w = re.search(r"\n\nThe session's answer will be added to this result when it replies \(up to \d+ minutes\)\.\Z", head)
    if w:
        head, tail = head[:w.start()], head[w.start():] + tail
    return head.rstrip("\n") + "\n\n" + sentence + tail


def validate(meta, body, max_body):
    """(rid, action, reason). `reason` is None when the task is valid. Reasons are fixed strings: they never echo file content."""
    tid = meta.get("id", "")
    rid = tid.lower() if ID_RE.fullmatch(tid) else None
    action = meta.get("action", "")
    action = action if action in ACTIONS else "unknown"
    if not tid:
        return rid, action, "missing id"
    if rid is None:
        return rid, action, "bad id: use 1-64 characters from A-Z a-z 0-9 _ -"
    if meta.get("from", "") not in ALLOWED_SENDERS:
        return rid, action, "from must be exactly " + " or ".join(ALLOWED_SENDERS)
    if action == "unknown":
        return rid, action, "missing or unknown action (" + ", ".join(ACTIONS) + ")"
    if len(body) > max_body:
        return rid, action, f"task text is longer than {max_body} characters"
    for k in ("target", "model", "effort"):
        v = meta.get(k, "")
        if v and not (TARGET_SHAPE_RE if k == "target" else SHAPE_RE).fullmatch(v):
            return rid, action, f"bad {k} value"
    folder = meta.get("folder", "")
    if folder and (re.search(r"[\x00-\x1f]", folder) or has_private(folder.replace("\\", "/")) or folder[:2].upper() == "V:"):
        return rid, action, "folder is not allowed"
    return rid, action, None


# Every action that is not read only: parse(cfg, meta, body) raises start.ActionError; run(bridge, rid, now, meta, body, params) returns
# (status, text). All of them pass the origin check first (Bridge._run_task).
# The functions are looked up by name at call time (a test may patch a module's function).
_ACTION_FUNCS = {"start": (start_mod, "parse", "run"), "send": (send_mod, "parse", "run"), "answer": (answer_mod, "parse", "run"),
                 "away": (away_mod, "parse", "run"), "job": (job_mod, "parse", "run"), "job-stop": (job_mod, "parse_stop", "run_stop")}


# ------------------------------------------------------------------------------------------------------------------ the bridge
class Bridge:
    """`alive(pid)` and `clock()` are injectable for tests. `log(text)` gets console lines (ids and statuses only). `origin` (tests) replaces the
    real origin check: a callable (vault, qpath) -> None when the task file may be accepted, else (status, fixed text)."""

    NOTICE_ASYNC = True                          # a notification runs on its own short-lived daemon thread (tests switch it off to stay deterministic)

    def __init__(self, cfg, *, clock=time.time, alive=None, log=print, launch=None, state_path=None, logs_dir=None,
                 notify=None, env=None, origin=None):
        self.cfg, self.clock, self.alive = cfg, clock, alive
        self.env = env
        self.sleep = time.sleep                  # injectable (tests): the courier lane polls the target's transcript once a second
        self.launch = launch or procs.real_launch            # the ONE function that starts processes; tests replace it
        self.logs_dir = Path(logs_dir) if logs_dir else LOGS_DIR
        self._lock = threading.RLock()           # the ONE lock: the Gate (state file), logging. Never held while a child process runs.
        self.gate = limits.Gate(state_path or (self.logs_dir / "bridge-state.json"), lambda: self.clock(), lock=self._lock)

        def safe_log(text):                      # a broken stdout (closed pipe, cp1252) must never stop the loop or turn a done task into a failure
            try:
                with self._lock:
                    log(text)
                    if log is print:             # redirected stdout is block-buffered: flush, or the lines die with the window
                        import sys
                        sys.stdout.flush()
            except Exception:
                pass
        self.log = safe_log
        self._notify = notify or (lambda title, text: notify_mod.notify(lambda *a, **k: self.launch(*a, **k), title, text, log=self.log))
        self.origin = origin or self._check_origin           # the origin rule (bridge.origin): the real git check unless a test gives its own
        self.stuck = set()                       # (name, mtime_ns, size) of files that could not be moved: not processed again in this run
        self.waits = {}                          # task file name -> {"first", "next", "key", "sha"}: sends that wait for a courier slot (this run only)
        self.wait_ok = True                      # False for `python -m bridge once`: no later poll of this process would run a waiting send
        self.recent = collections.deque()        # when files were handled (rolling hour)
        self.warned = set()                      # one-off log lines of this run
        self.cur = {}                            # the per-task facts of the task being handled ({"origin": "ok"} once the origin check passed)
        self._git = None                         # the resolved git path (once); False when there is none
        self._git_format = None                  # the vault repo's object format (once it was answered)
        self.turn_ran = False                    # set by send.lane_a: a headless turn ran in this poll; the poll ends after the task that ran it
        self._fu = None                          # the pending reply-capture follow-ups (loaded from the state file at first use; see followup.py)
        self._notice_threads = []                # the live notification threads

    def _warn_once(self, key, text):
        with self._lock:
            if key in self.warned:
                return
            self.warned.add(key)
        self.log(text)

    # -------------------------------------------------------------- loop
    def poll_once(self):
        """One poll. Returns the number of task files handled. Raises BridgeDisabled when config says off."""
        self.turn_ran = False
        if not self.cfg["enabled"]:
            raise BridgeDisabled("the bridge is switched off (enabled is false in config/bridge.json)")
        try:
            paths = ensure_dirs(self.cfg)
        except (PathProblem, OSError) as e:
            self.log(f"bridge: paths not usable: {e}")
            return 0
        now = self.clock()
        while self.recent and now - self.recent[0] >= HOUR_S:
            self.recent.popleft()
        room = min(self.cfg["max_per_poll"], self.cfg["max_per_hour"] - len(self.recent))
        done = 0
        try:                                                     # files that are not tasks leave the queue first (once per poll)
            self._move_strays(paths, self._queue_entries(paths["queue"]), now)
        except Exception:
            self._warn_once("stray-pass", "bridge: moving a file that is not a task failed; it is retried")
        cands = list(self._candidates(paths["queue"], now))
        if len(cands) > 1 and self.cfg["send"].get("headless") is True:
            # a headless send (`lane: headless`) is handled AFTER the other tasks of the same poll: the headless turn can run for minutes
            late = {c[0]: self._is_headless_send(paths, c[0], now) for c in cands}
            cands.sort(key=lambda c: late[c[0]])         # stable: the order inside each group stays by file name
        names = {c[0] for c in cands}
        for gone in [k for k in self.waits if k not in names]:
            del self.waits[gone]                         # the file left the queue (or cannot be read now): it is not waiting any more
        for name, st in cands:
            if done >= room:
                break
            w = self.waits.get(name)
            if w is not None:
                if w["key"] != (st.st_mtime_ns, st.st_size):
                    del self.waits[name]                 # the file was rewritten: a new task, handled now
                elif now < w["first"] - 5.0:             # the clock was set back: wait a short time from now (never a retry per poll,
                    w["first"], w["next"] = now, now + limits.WAIT_MIN_S       # never parked until the old time comes round again)
                    continue
                elif now < w["next"]:
                    continue                             # waits for a courier slot: not yet
            ctx = {"rid": None, "action": "unknown"}
            outcome = None
            try:
                outcome = self._handle(paths, name, st, now, ctx)
            except Exception as e:
                where, tb = "", e.__traceback__
                while tb is not None:                    # console only: the innermost bridge frame (file name and line, never content)
                    where = f"{os.path.basename(tb.tb_frame.f_code.co_filename)}:{tb.tb_lineno}"
                    tb = tb.tb_next
                self.log(f"bridge: task error location {where} winerror {getattr(e, 'winerror', None)}")
                self._crash(paths, name, st, now, ctx, type(e).__name__)
            if outcome != limits.WAIT:                   # a send that only waits again does not use up the hourly task budget (it still
                self.recent.append(now)                  # counts for this poll, and waiting tasks are capped: limits.WAIT_MAX_TASKS)
            done += 1
            if self.turn_ran:
                break                                    # a headless turn can take minutes: what arrived meanwhile is classified afresh by the next poll
        try:
            followup_mod.poll(self, paths)               # read-only: fills in the answers of sessions that got a message; never launches anything
        except Exception as e:
            self.log(f"bridge: follow-up pass failed ({type(e).__name__})")
        try:
            autopilot_mod.tick(self, paths)              # dry run only: logs what it would nudge and who waits for the owner; never sends
        except Exception as e:
            self.log(f"bridge: autopilot pass failed ({type(e).__name__})")
        return done

    def _queue_entries(self, qdir):
        try:
            return sorted(os.scandir(qdir), key=lambda e: e.name)
        except OSError:
            return []

    def _is_headless_send(self, paths, name, now):
        """Will this task file be a headless turn (a `send` with `lane: headless` to a closed session that lane A may use)? Any doubt answers
        False (handled in the normal order)."""
        try:
            raw = read_scan(os.path.join(paths["queue"], name))
            if raw is None or len(raw) > self.cfg["max_file_bytes"]:
                return False
            meta, _body = parse_task_text(raw.decode("utf-8"))
            if meta.get("action") != "send" or not self.cfg["actions"].get("send") or meta.get("lane") != "headless":
                return False
            sess, why = send_mod.resolve(self.cfg, meta.get("target", ""), now, self.alive)
            if why or send_mod.liveness(self.cfg, sess["sid"], self.alive) != "closed" or send_mod.reopening(self, sess["sid"]):
                return False
            return send_mod.headless_blocked(self.cfg, sess) is None
        except Exception:
            return False

    # -------------------------------------------------------------- the origin check (git)
    def _resolve_git(self):
        """The git executable, or None. NEVER searched in the current folder: an absolute `origin.git` is accepted as it is (it must be an
        existing file named git.exe, or git outside Windows); otherwise the entries of PATH that are absolute and are not the repo, the vault
        or the current folder (or inside them) are searched for that file name."""
        want = "git.exe" if os.name == "nt" else "git"

        def good(p):
            return _is_abs(p) and os.path.basename(p).lower() == want and os.path.isfile(p)
        conf = str(self.cfg["origin"]["git"])
        if _is_abs(conf):
            return conf if good(conf) else None
        barred = [os.path.realpath(self.cfg["vault"]), str(REPO)]
        try:
            barred.append(os.getcwd())
        except OSError:
            pass
        env = self.env if self.env is not None else os.environ
        path = next((v for k, v in env.items() if k.upper() == "PATH"), "")
        for d in str(path).split(os.pathsep):
            d = d.strip().strip('"')
            if not _is_abs(d) or any(inside(d, b) for b in barred):
                continue
            cand = os.path.join(d, want)
            if good(cand):
                return cand
        return None

    def _git_path(self):
        """The resolved git (once); None when there is none ("git not available": the origin check then refuses, logged once)."""
        with self._lock:
            known = self._git
        if known is None:
            found = self._resolve_git()
            with self._lock:
                self._git = found or False
            known = found or False
            if not found:
                self._warn_once("git", "bridge: git was not found or is not usable (git not available); start and send are refused")
        return known or None

    def _git_run(self, argv, vault, stdin_text=None):
        """One fixed git command through the injectable launcher: cwd = the vault, GIT_TIMEOUT_S per try and GIT_TRIES tries, the minimal environment plus GIT_ENV (no system or
        global git config, no prompt, no optional locks); never under the lock. The launcher's result, or None (no git, an error, a timeout)."""
        env = procs.minimal_env(self.env)
        env.update(GIT_ENV)
        why = "gave no answer"
        for _ in range(GIT_TRIES):                             # only "no answer" is retried; whatever git answers is returned as it is
            try:
                res = self.launch(argv, env=env, cwd=vault, stdin_text=stdin_text, wait=True, timeout=GIT_TIMEOUT_S, no_window=True)
            except Exception:
                why = "could not run"
                continue
            if res is None or res.timed_out:
                why = "gave no answer"
                continue
            return res
        self._warn_once("git-run", f"bridge: the git origin check {why}; start and send are refused")
        return None

    def _git_rc(self, make_argv, vault, qpath):
        """The exit code of one fixed git question about the task file (0 or 1 are answers), or None when it cannot be answered: no git, an
        error, a timeout, an exit code other than 0 or 1 (128: not a repository, a fatal error)."""
        git = self._git_path()
        if not git:
            return None
        rel = os.path.relpath(qpath, vault).replace("\\", "/")
        res = self._git_run(make_argv(git, vault, rel), vault)
        if res is None:
            return None
        if res.returncode not in (0, 1):
            self._warn_once("git-run", "bridge: the git origin check gave no answer; start and send are refused")
            return None
        return res.returncode

    def _object_format(self, vault):
        """The vault repo's object format ("sha1" or "sha256"), asked once per run; None when git gives no usable answer."""
        with self._lock:
            known = self._git_format
        if known:
            return known
        git = self._git_path()
        if not git:
            return None
        res = self._git_run(git_format_argv(git, vault), vault)
        fmt = str(res.stdout or "").strip() if res is not None and res.returncode == 0 else ""
        if fmt not in OBJECT_FORMATS:
            return None
        with self._lock:
            self._git_format = fmt
        return fmt

    def _known(self, vault, qpath):
        """Does the vault's git repo already hold this file's content as an object? True / False / None (not known). A file that a pull wrote
        is in the object store BEFORE it is in the working tree, whatever the index says at that moment (a pull
        still running, a path that differs in case). The file is read here (at most 1 MB, a regular file only); nothing is written."""
        git = self._git_path()
        if not git:
            return None
        fmt = self._object_format(vault)
        if fmt is None:
            return None
        if _regular(qpath) is None:
            return None
        data = read_scan(qpath)
        if data is None or len(data) >= SCAN_BYTES:
            return None
        ids = blob_ids(data, fmt)
        res = self._git_run(git_known_argv(git, vault), vault, stdin_text="".join(i + "\n" for i in ids))
        if res is None or res.returncode != 0:
            return None
        lines = str(res.stdout or "").splitlines()
        if len(lines) != len(ids):
            return None
        known = False
        for i, ln in zip(ids, lines):
            if ln == i + " missing":
                continue
            if not ln.startswith(i + " ") or not _BATCH_LINE.fullmatch(ln[len(i) + 1:]):
                return None
            known = True
        return known

    def _tracked(self, vault, qpath):
        """Is this queue file tracked (or committed) by the vault's git repo? True / False / None (not known)."""
        rc = self._git_rc(git_argv, vault, qpath)
        return None if rc is None else rc == 0

    def _ignored(self, vault, qpath):
        """Is this queue file's path ignored by the vault's git repo? True / False / None (not known)."""
        rc = self._git_rc(git_ignore_argv, vault, qpath)
        return None if rc is None else rc == 0

    def _check_origin(self, vault, qpath):
        """The real origin check: None when the task file was written on this PC (its path is ignored by the vault repo, it is not tracked
        under any letter case, AND the repo does not already hold its content), else (status, fixed text), always `needs-owner`. Anything that cannot be answered is a refusal (git missing, an error, a timeout, the vault
        is not a git repository)."""
        ignored = self._ignored(vault, qpath)
        if ignored is None:
            return "needs-owner", origin_mod.ORIGIN_UNKNOWN
        if not ignored:
            tracked = self._tracked(vault, qpath)              # a tracked file is reported as tracked, not as "not ignored"
            if tracked is True:
                return "needs-owner", origin_mod.ORIGIN_TRACKED
            return "needs-owner", origin_mod.ORIGIN_NOT_IGNORED if tracked is False else origin_mod.ORIGIN_UNKNOWN
        tracked = self._tracked(vault, qpath)
        if tracked is True:
            return "needs-owner", origin_mod.ORIGIN_TRACKED
        if tracked is None:
            return "needs-owner", origin_mod.ORIGIN_UNKNOWN
        known = self._known(vault, qpath)                      # the content itself: never one the vault's git already holds
        if known is True:
            return "needs-owner", origin_mod.ORIGIN_KNOWN
        if known is None:
            return "needs-owner", origin_mod.ORIGIN_UNKNOWN
        return None

    def _send_notice(self, text):
        """Show the owner a fixed notice. It runs on its OWN short-lived daemon thread (a toast can take 10 s): never on the task loop. (`NOTICE_ASYNC = False`, for tests, runs it inline.)"""
        def run():
            try:
                self._notify(notify_mod.TITLE, text)
            except Exception:
                self._warn_once("notify", "bridge: a Windows notification could not be shown")
        if not self.NOTICE_ASYNC:
            run()
            return
        try:
            t = threading.Thread(target=run, name="bridge-notice", daemon=True)
            t.start()
            with self._lock:
                self._notice_threads = [x for x in self._notice_threads if x.is_alive()] + [t]
        except Exception:
            self._warn_once("notify", "bridge: a Windows notification could not be shown")

    def flush_notices(self, timeout=5.0):
        """Wait (at most `timeout` s in all) for the notification threads that are running; True when none is left."""
        end = time.monotonic() + timeout
        with self._lock:
            threads = list(self._notice_threads)
        for t in threads:
            t.join(max(0.0, end - time.monotonic()))
        return not any(t.is_alive() for t in threads)

    def _move_strays(self, paths, entries, now):
        """A file in the queue that is not a task (not *.md) is, once old enough, moved to the done folder with a log line (never deleted, never
        left there for ever). Never moved: `.gitkeep`, `desktop.ini`, `Thumbs.db`, names ending in .tmp, .part, .crdownload or ~ (a writer's temp
        file), and any file younger than STRAY_MIN_AGE_S (or the settle time, when that is longer)."""
        for e in entries:
            name = e.name
            low = name.lower()
            if low.endswith(".md"):
                continue
            if low in STRAY_NEVER_NAMES or low.endswith(STRAY_NEVER_SUFFIXES):
                continue
            st = _regular(e.path)
            if st is None or (name, st.st_mtime_ns, st.st_size) in self.stuck:
                continue
            keep = max(float(self.cfg["settle_s"]), STRAY_MIN_AGE_S)
            if st.st_mtime <= now and now - st.st_mtime < keep:
                continue
            outcome = self._move_checked(paths, name, None)
            if outcome == "moved":
                self.log("bridge: a file that is not a task (not *.md) was moved from the queue to the done folder")
                with self._lock:
                    self._log_line(paths, hash_id("file", name), "none", "done", "a file that is not a task was moved to the done folder", self.clock())
            elif outcome == "failed":
                self.stuck.add((name, st.st_mtime_ns, st.st_size))
                self._warn_once("stray-" + name, "bridge: a file that is not a task could not be moved to the done folder")

    def _move_checked(self, paths, name, handled):
        """The ONE way a file leaves the queue (handled tasks and strays alike). `handled` is (sha256 hex, size) of the bytes the handler parsed, or
        None. Returns "moved", "changed" or "failed".
          - the file is read again: when its bytes are not the handled ones it is NOT moved ("changed": it stays as a new task, the result
            already written stays for the old id, the next poll treats it afresh);
          - after the rename the file in done/ is read once more: when a writer replaced it between the check and the rename it is put back
            (see _refile)."""
        qpath = os.path.join(paths["queue"], name)
        cur, st = read_scan(qpath), _regular(qpath)
        if cur is None or st is None:
            return "failed"
        if handled is not None and (hashlib.sha256(cur).hexdigest(), st.st_size) != handled:
            self.log("bridge: a queued file was replaced while it was handled; it stays in the queue as a new task")
            return "changed"
        dest = self._move(paths, name)
        if not dest:
            return "failed"
        got = read_scan(dest)
        if got is not None and got != cur:               # a writer replaced the file between the last look and the rename
            return self._refile(paths, name, dest, got)
        return "moved"

    def _refile(self, paths, name, dest, got):
        """The file that was just moved to done/ is not the one that was looked at (a writer replaced it in between). It goes back to the queue
        under its own name when that is free (it is a new task there); else it stays in done/ and a `failed` result under a hash id says so."""
        qpath = os.path.join(paths["queue"], name)
        try:
            if not os.path.lexists(qpath) and inside(qpath, paths["queue"]):
                os.rename(dest, qpath)                   # never os.replace: a file created in between is kept
                self.log("bridge: a queued file was replaced while it was being filed; it is back in the queue as a new task")
                return "changed"
        except OSError:
            pass
        rid = hash_id("changed", name + hashlib.sha256(got).hexdigest()[:16])
        self.log("bridge: a queued file was replaced while it was being filed and could not be put back; it stays in the done folder")
        try:
            write_result(paths["results"], rid, "failed", "unknown", f"Failed: {FAIL_CHANGED}.", self.clock(), "")
            with self._lock:
                self._log_line(paths, rid, "none", "failed", FAIL_CHANGED, self.clock())
        except Exception:
            self._warn_once("refile-result", "bridge: the result for a file that changed while it was being filed could not be written")
        return "moved"

    def _candidates(self, qdir, now):
        try:
            entries = sorted(os.scandir(qdir), key=lambda e: e.name)
        except OSError as e:
            self.log(f"bridge: cannot list the queue folder ({type(e).__name__})")
            return
        for e in entries:
            name = e.name
            if name.startswith(".") or not name.lower().endswith(".md"):
                continue
            st = _regular(e.path)                      # skips symlinks, junctions, folders and other special files
            if st is None or (name, st.st_mtime_ns, st.st_size) in self.stuck:
                continue
            if self.cfg["settle_s"] > 0 and -5.0 <= now - st.st_mtime < self.cfg["settle_s"]:
                continue                               # may still be written. A modification time clearly in the future (more than 5 s) counts as
                #                                        settled: it is never parked. A few milliseconds ahead is clock granularity on a file
                #                                        written just now, so that still waits.
            yield name, st

    # -------------------------------------------------------------- one task
    def _handle(self, paths, name, st, now, ctx):
        """Handle one task file. `self.cur` (the per-task facts: the origin check's outcome) starts empty and is emptied again when the
        handling ends, however it ends: the facts of a finished task never describe anything after it."""
        self.cur = {}
        try:
            return self._handle_task(paths, name, st, now, ctx)
        finally:
            self.cur = {}

    def _handle_task(self, paths, name, st, now, ctx):
        qpath = os.path.join(paths["queue"], name)
        data, reason, meta, body = None, None, {}, ""
        st0 = _regular(qpath)
        raw = read_scan(qpath)                  # up to 1 MB
        handled = (hashlib.sha256(raw).hexdigest(), st0.st_size) if raw is not None and st0 is not None else None     # the exact bytes that are handled
        if raw is None:
            reason = "file could not be read"
        elif st.st_size > self.cfg["max_file_bytes"] or len(raw) > self.cfg["max_file_bytes"]:
            reason = f"file is larger than {self.cfg['max_file_bytes']} bytes"
        else:
            data = raw
        src = _source(name, data)
        ctx["src"] = src
        rid = None
        if data is not None:
            try:
                meta, body = parse_task_text(data.decode("utf-8"))
            except UnicodeDecodeError:
                reason = "file is not valid UTF-8 text"
            except TaskError as e:
                meta = e.meta or {}
                reason = "frontmatter is not valid (a first line ---, `key: value` lines, a closing ---)"
            if reason is None:
                rid, ctx["action"], reason = validate(meta, body, self.cfg["max_body_chars"])
            else:
                tid = meta.get("id", "")
                rid = tid.lower() if ID_RE.fullmatch(tid) else None
                a = meta.get("action", "")
                ctx["action"] = a if a in ACTIONS else "unknown"
        rid_final = rid or hash_id("bad", name)
        ctx["rid"] = rid_final
        existing = read_header(os.path.join(paths["results"], rid_final + ".md"))
        if existing is not None:
            ours = existing.get("from") == RESULT_FROM and existing.get("source") == src
            if ours and existing.get("status") in FINAL:
                self.log(f"bridge: {rid_final} already has a final result; moving the task file only")
                self._finish_file(paths, name, st, rid_final, ctx["action"], existing["status"], "recovered after restart: file moved, result unchanged", now, handled)
                return
            if not ours:
                reason = "duplicate id"
                rid_final = self._dup_id(paths, name, src)
                ctx["rid"] = rid_final
                if rid_final is None:
                    self._finish_file(paths, name, st, hash_id("dup", name), ctx["action"], "failed", "duplicate id; no result written", now, handled)
                    return
                again = read_header(os.path.join(paths["results"], rid_final + ".md"))
                if again and again.get("from") == RESULT_FROM and again.get("source") == src and again.get("status") in FINAL:
                    self._finish_file(paths, name, st, rid_final, ctx["action"], again["status"], "recovered after restart: file moved, result unchanged", now, handled)
                    return
        # A passphrase (or old one-time code) line is no longer used: it is never checked, echoed or logged, and the file is not rewritten. The
        # result says so with one fixed sentence.
        note = origin_mod.NOTE_PASSPHRASE if ("passphrase" in meta or "code" in meta) else ""
        if reason:
            write_result(paths["results"], rid_final, "failed", ctx["action"], f"Failed: {reason}.", now, src, note)
            return self._finish_file(paths, name, st, rid_final, ctx["action"], "failed", reason, now, handled)
        write_result(paths["results"], rid_final, "in-progress", ctx["action"], f"Picked up at {iso(now)}.", now, src)
        waited = self.waits.get(name)
        if waited is not None and (handled is None or waited.get("sha") != handled[0]):
            del self.waits[name]                         # not the bytes that waited: a new task (counted by the loop guard like any other)
            waited = None
        if waited is not None:
            self.cur["wait_first"] = waited["first"]     # the bridge's own retry of a task that waited for a courier slot (send.courier_wait)
        status, text = self._run_task(ctx["action"], now, meta, body, rid_final, qpath)
        if status == limits.WAIT:
            return self._wait_task(paths, name, st, rid_final, ctx, text, src, handled)
        self.waits.pop(name, None)
        if status == "done" and lacks_verify(ctx["action"], body):          # only when the message was passed on; a refusal or failure says nothing about it
            text = insert_before_tail(text, NOTE_NO_VERIFY)
        cleaned = False
        if status == "done" and ctx["action"] in READ_ONLY_ACTIONS and self.cfg.get("real_paths") is True:
            text, cleaned = unmask_home(fixed_or_clean(text)), True      # cleaned exactly once, here; then only the bridge's own `<home>` mark is undone
        write_result(paths["results"], rid_final, status, ctx["action"], text, self.clock(), src, note, already_clean=cleaned)
        self._finish_file(paths, name, st, rid_final, ctx["action"], status, text.splitlines()[0] if text else "", now, handled)

    def _wait_task(self, paths, name, st, rid, ctx, text, src, handled=None):
        """A send that waits for a courier slot: the task file STAYS in the queue, its result stays `in-progress` with a fixed sentence and
        the time of the next try, and the poll passes it by until then. Kept in memory only: after a bridge restart the task is simply
        tried again at once (and waits again when the limit is still full). Nothing was delivered, queued or launched for it."""
        t = self.clock()
        try:
            secs = min(max(float(text), limits.WAIT_MIN_S), limits.HOUR_S + 60.0)
        except (TypeError, ValueError):
            secs = limits.WAIT_MIN_S
        first = min(self.waits.get(name, {}).get("first", t), t)
        self.waits[name] = {"first": first, "next": t + secs, "key": (st.st_mtime_ns, st.st_size), "sha": handled[0] if handled else None}
        when = time.strftime("%H:%M", time.localtime(t + secs))
        write_result(paths["results"], rid, "in-progress", ctx["action"],
                     WAIT_TEXT.format(limit=self.cfg["send"]["max_couriers_per_hour"], when=when), t, src)
        self.log(f"bridge: {rid} {ctx['action']} waits for a courier slot; next try at about {when}")
        return limits.WAIT

    def _dup_id(self, paths, name, src):
        """A result id for a duplicate: a hash of the file name, else of name+content; None when both are taken by someone else's result."""
        for cand in (hash_id("dup", name), hash_id("dup", name + src)):
            h = read_header(os.path.join(paths["results"], cand + ".md"))
            if h is None or (h.get("from") == RESULT_FROM and h.get("source") == src):
                return cand
        return None

    def _run_task(self, action, now, meta, body, rid, qpath=None):
        """(status, text). `status` needs nothing. `start` and `send`: parse/validate, action switched on, then the ORIGIN check (the task file
        was written on this PC: bridge.origin; a call without `qpath` has no proof, so it refuses), then state usable, rate limit and the
        action. A task file is never an approval for anything: the wrapper line the session sees says so."""
        self.cur.pop("sender", None)                           # never a sender left over from an earlier direct call
        if action in READ_ONLY_ACTIONS:                        # read only: no origin check, no sender, nothing launched, queued or sent
            return self._run_action(action, now, meta.get("target", ""))
        try:
            mod, parse_name, run_name = _ACTION_FUNCS[action]
            params = getattr(mod, parse_name)(self.cfg, meta, body)
        except start_mod.ActionError as e:
            return "failed", f"Failed: {e}."
        if not self.cfg["actions"].get(action):
            return "needs-owner", f"action {action} is switched off; the owner enables it after review"
        if action == "start" and meta.get("from", "") == DISCORD_SENDER and not (
                qpath and DISCORD_START_NAME_RE.fullmatch(os.path.basename(str(qpath)))):
            return "needs-owner", DISCORD_START_NAME
        self.cur["sender"] = meta.get("from", "")              # validated (validate()): one of ALLOWED_SENDERS; the wrapper line names it (procs.sender_of)
        refused = self._origin_verdict(qpath)                  # once per task, BEFORE any slot is taken or anything is launched
        if refused:
            return refused
        try:
            self.gate.probe()
            return getattr(mod, run_name)(self, rid, now, meta, body, params)
        except limits.StateError:
            return "needs-owner", FIXED_STATE

    def _origin_verdict(self, qpath):
        """None when the origin check passed (and `self.cur["origin"]` says so), else (status, fixed text). Fails closed on any problem."""
        self.cur.pop("origin", None)
        if qpath is None:
            return "needs-owner", origin_mod.ORIGIN_UNKNOWN
        try:
            refused = self.origin(os.path.realpath(self.cfg["vault"]), qpath)
        except Exception:
            self._warn_once("origin-error", "bridge: the origin check failed to run; start and send are refused")
            return "needs-owner", origin_mod.ORIGIN_UNKNOWN
        if refused is not None:
            return refused
        self.cur["origin"] = origin_mod.ORIGIN_OK
        return None


    def _run_action(self, action, now, target=""):
        """(status, text) for `status` and `status-digest` (both read only); `target` (shape-validated) is only ever compared as a string against
        session names. A switched-off action gives the same fixed `needs-owner` wording as start and send."""
        if action not in READ_ONLY_ACTIONS or not self.cfg["actions"].get(action):
            return "needs-owner", f"action {action} is switched off; the owner enables it after review"
        if action == "status-digest":
            digest, counts = status_mod.build_digest(self.cfg, now=self.clock(), alive=self.alive, target=target or None, final=False,
                                                        logs_dir=self.logs_dir)   # write_result cleans
            return "done", f"Session digest as of {iso(self.clock())}.\n\n{digest}"
        report, counts = status_mod.build_report(self.cfg, now=self.clock(), alive=self.alive, target=target or None, final=False,
                                                    logs_dir=self.logs_dir)   # write_result cleans
        return "done", f"Session status as of {iso(self.clock())}.\n\n{report}"

    def _finish_file(self, paths, name, st, rid, action, status, note, now, handled=None):
        """Move the task file to the done folder (never overwrite, never delete), then append the log line. `handled` is (sha256, size) of the
        bytes that were handled: a file that is no longer those bytes (a writer re-used the name) is NOT moved: it stays as a new task."""
        outcome = self._move_checked(paths, name, handled)
        if outcome == "changed":
            note = (note + " (the file was replaced while it was handled; the new one is a new task)")[:200]
        elif outcome != "moved":
            self.stuck.add((name, st.st_mtime_ns, st.st_size))
            note = (note + " (task file could not be moved)")[:200]
            self.log(f"bridge: {rid} could not move {name!r} to the done folder; it stays and will not be handled again in this run")
        self._log_line(paths, rid, action, status, note, self.clock())
        self.log(f"bridge: {rid} {action} {status}")

    def _move(self, paths, name):
        """The destination path, or None. Never overwrites (a taken name gets a -N suffix). A sharing violation (PermissionError: another
        process has the file open, which happens on Windows with a writer's or a reader's handle) is retried MOVE_TRIES times with
        short pauses (about 1.3 s) before the file is left for the next poll."""
        src = os.path.join(paths["queue"], name)
        stem, ext = os.path.splitext(name)
        n = tries = 0
        while n <= 10000:
            dest = os.path.join(paths["done"], name if n == 0 else f"{stem}-{n}{ext}")
            n += 1
            try:
                if os.path.lexists(dest):
                    continue
                if not inside(dest, paths["done"]):
                    return None
                os.rename(src, dest)             # never os.replace: rename fails when the destination exists (a file created in between is kept)
                return dest
            except FileExistsError:
                continue                         # taken since the check: try the next suffix
            except PermissionError:
                tries += 1
                if tries >= MOVE_TRIES:
                    return None
                n -= 1                           # the same destination again
                _sleep(MOVE_PAUSE_S[min(tries, len(MOVE_PAUSE_S)) - 1])
            except OSError:
                return None
        return None

    def _crash(self, paths, name, st, now, ctx, cls):
        rid = ctx["rid"] or hash_id("bad", name)
        self.log(f"bridge: error on a task file ({cls})")
        try:
            write_result(paths["results"], rid, "failed", ctx["action"], f"Failed: internal error ({cls}).", self.clock(), ctx.get("src", ""))
            self._finish_file(paths, name, st, rid, ctx["action"], "failed", f"internal error ({cls})", now)
        except Exception as e2:
            self.stuck.add((name, st.st_mtime_ns, st.st_size))
            self.log(f"bridge: could not record the failure ({type(e2).__name__}); file left in place")

    def _log_line(self, paths, rid, action, status, note, now):
        """Append `- HH:MM:SS <id> <action> <status> <note>` to bridge-YYYY-MM-DD.md. Append only; no task text; the note is cleaned and short."""
        try:
            d = paths["log"]
            path = os.path.join(d, "bridge-" + time.strftime("%Y-%m-%d", time.localtime(now)) + ".md")
            if os.path.islink(path) or not inside(path, d):
                raise OSError("log path is a symlink or leaves the log folder")
            note = " ".join(fixed_or_clean(note).split())[:120]
            safe_id = rid if ID_RE.fullmatch(rid or "") else hash_id("bad", str(rid))
            line = f"- {time.strftime('%H:%M:%S', time.localtime(now))} {safe_id} {action} {status} {note}".rstrip() + "\n"
            lead = ""
            if os.path.exists(path) and os.path.getsize(path):
                with open(path, "rb") as f:
                    f.seek(-1, 2)
                    lead = "" if f.read(1) == b"\n" else "\n"
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(lead + line)
        except OSError as e:
            self.log(f"bridge: log write failed ({type(e).__name__})")

    # -------------------------------------------------------------- run
    def run(self, sleep=time.sleep, should_stop=lambda: False):
        """Poll until `should_stop()` or Ctrl+C. Every poll is its own try/except: an error is logged (class name) and the loop goes on."""
        if autopilot_mod.off_at_start(self.logs_dir, self.clock()):       # the kill switch's default: every start of the loop begins with autopilot off
            self.log("bridge: autopilot was on from an earlier run; switched off")
        try:
            while not should_stop():
                try:
                    self.poll_once()
                except BridgeDisabled:
                    raise
                except Exception as e:
                    self.log(f"bridge: poll error ({type(e).__name__})")
                if self.turn_ran:
                    continue                                 # a poll that ended after a headless turn: the next one starts at once, with no sleep
                sleep(float(self.cfg["poll_s"]))
        except KeyboardInterrupt:
            self.log("bridge: stopped (Ctrl+C)")


# ------------------------------------------------------------------------------------------------------------------ single instance
class LockError(Exception):
    pass


class InstanceLock:
    """An exclusively created lock file holding our pid. A leftover file whose pid is dead is taken over; a live one refuses."""

    def __init__(self, path=None, alive=None):
        self.path = Path(path) if path else LOCK_PATH
        self.alive = alive or status_mod.pid_alive
        self.held = False

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    pid = int(self.path.read_text(encoding="utf-8").strip() or 0)
                except (OSError, ValueError):
                    pid = 0
                if pid and pid != os.getpid() and self.alive(pid):
                    raise LockError(f"another bridge is already running (pid {pid})")
                try:
                    os.unlink(self.path)             # stale lock of a dead process
                except OSError:
                    raise LockError("could not take over a stale lock file")
                continue
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            self.held = True
            return self
        raise LockError("could not create the lock file")

    def release(self):
        if self.held:
            self.held = False
            try:
                os.unlink(self.path)
            except OSError:
                pass

    def __enter__(self):
        return self.acquire()

    def __exit__(self, *a):
        self.release()
