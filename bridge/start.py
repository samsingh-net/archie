"""The `start` action: open a new Claude Code session in a visible Windows Terminal tab.

Flow (core.py has already checked: the action is on, the task's origin check passed): the loop guard (bridge.loopguard), rate limit (persisted), write the spec and the
wrapped prompt to logs/bridge-starts/, then start
    wt.exe -w new new-tab --title <name> -d <real folder> <python> -I <repo>\\bridge\\launch.py <spec>
(argv list, shell=False, no waiting, clean environment). launch.py re-validates the spec and runs claude. The message text never goes on
the wt command line: only the spec path does. Every task-derived argv value is validated against a regex or a closed set first."""
import json
import os
import re
import sys
from pathlib import Path

from bridge.mailbox import inside

from . import loopguard
from . import origin as origin_mod
from . import procs
from . import status as status_mod

HERE = Path(__file__).resolve().parent
REPO = HERE.parent                                   # the bridge's own repo, detected from the package location
LAUNCH_PY = HERE / "launch.py"
FORBIDDEN_PARTS = (".claude", ".git", "hooks", "scripts", "logs", "node_modules", ".venv")
PERMISSION_MODES = ("auto", "default", "manual", "plan", "acceptEdits")      # start.permission_mode (config); never dontAsk or bypassPermissions
TASK_MODES = ("auto", "default", "manual")                                   # what a start task's own `mode:` field may say
MODE_TEXT = "mode must be auto, default or manual"
MODE_CEILING_TEXT = "mode auto is not allowed: the config's start.permission_mode is not auto"
MODE_PLAN_TEXT = "a mode field is not allowed: the config's start.permission_mode is plan"
STARTS_DIRNAME = "bridge-starts"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,39}")
BAD_FOLDER_CHARS = re.compile(r"[\x00-\x1f\x7f\"';&|<>%^`$]")
DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


class ActionError(Exception):
    """A task problem with a fixed reason text (never task content)."""


def _parts(p):
    return [x.rstrip(" .").lower() for x in re.split(r"[\\/]+", str(p)) if x]


def inside_own_repo(path, cfg):
    """True when `path` (real path) is inside the bridge's own repo: the detected repo root or a `start.deny_inside` folder."""
    return any(inside(path, d) for d in list(cfg["start"]["deny_inside"]) + [str(REPO)])


def denied(path, cfg):
    """The bare deny_exact folders (D:\\Agents itself), anything inside the bridge's own repo, and any path with a part called .claude,
    .git, hooks, scripts, logs, node_modules or .venv (case-insensitive)."""
    n = os.path.normcase(os.path.realpath(path))
    if any(n == os.path.normcase(os.path.realpath(d)) for d in cfg["start"]["deny_exact"]):
        return True
    return inside_own_repo(path, cfg) or any(p in FORBIDDEN_PARTS for p in _parts(path))


def check_folder(raw, cfg):
    """The folder's REAL path, or ActionError. One fixed reason for every failure (no oracle on which rule hit)."""
    bad = ActionError("folder is not allowed")
    raw = str(raw or "")
    if not raw.strip() or BAD_FOLDER_CHARS.search(raw) or not DRIVE_RE.match(raw) or raw != raw.strip():
        raise bad
    if status_mod.is_hidden(raw, cfg) or not os.path.isdir(raw):
        raise bad
    real = os.path.realpath(raw)
    if BAD_FOLDER_CHARS.search(real) or not DRIVE_RE.match(real + "\\") or status_mod.is_hidden(real, cfg):
        raise bad
    if not os.path.isdir(real) or not status_mod.allowlisted(real, cfg):
        raise bad
    if denied(real, cfg) or any(p in FORBIDDEN_PARTS for p in _parts(raw)):
        raise bad
    return real


NEW_LEAF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
RESERVED_LEAVES = frozenset(["con", "prn", "aux", "nul", "private"] + [f"com{i}" for i in range(1, 10)] + [f"lpt{i}" for i in range(1, 10)])


def new_folder(raw, cfg):
    """The path of a NEW project folder a start task may have created, or None. Only a folder that does not exist yet, directly
    inside one of `start.create_under` (code default: none; that parent must exist, be a real folder, be allowlisted and not hidden), with
    a plain name: letters, digits, _ and -, no dot, no space, not a forbidden or reserved name. Nothing is created here."""
    raw = str(raw or "")
    if not raw or raw != raw.strip() or BAD_FOLDER_CHARS.search(raw) or not DRIVE_RE.match(raw) or os.path.lexists(raw):
        return None
    parent, leaf = os.path.split(raw.rstrip("\\/"))
    if not NEW_LEAF_RE.fullmatch(leaf) or leaf.lower() in RESERVED_LEAVES or leaf.lower() in FORBIDDEN_PARTS or "privat" in leaf.lower():
        return None                                      # "privat": status hides any folder whose name holds it, so its session would be invisible
    if not os.path.isdir(parent) or os.path.islink(parent) or status_mod.is_hidden(parent, cfg):
        return None
    real = os.path.realpath(parent)
    if os.path.normcase(real) != os.path.normcase(os.path.abspath(parent)):                # a junction or link in the parent path
        return None
    roots = [os.path.normcase(os.path.realpath(r)) for r in cfg["start"].get("create_under", [])]
    if os.path.normcase(real) not in roots or not status_mod.allowlisted(real, cfg) or inside_own_repo(real, cfg):
        return None
    path = os.path.join(real, leaf)
    if status_mod.is_hidden(path, cfg) or os.path.lexists(path) or any(p in FORBIDDEN_PARTS for p in _parts(path)):
        return None
    if status_mod.enc_hidden(status_mod.encode_cwd(path), cfg) and not status_mod.enc_hidden(status_mod.encode_cwd(real), cfg):
        return None                                      # the new name itself would make the session's transcript folder a hidden one
    return path


def create_folder(path, cfg):
    """Make the new project folder (one level, never parents) and return its checked real path, or ActionError."""
    try:
        os.mkdir(path)
    except OSError:
        raise ActionError("folder is not allowed")
    return check_folder(path, cfg)


def _exe_ok(path, leaf):
    p = str(path or "")
    return bool(p) and os.path.isabs(p) and p.replace("/", "\\").lower().endswith("\\" + leaf) and not BAD_FOLDER_CHARS.search(p) \
        and os.path.exists(p) and not os.path.isdir(p)


def parse(cfg, meta, body):
    """dict(name, folder, model, effort, claude_exe, wt) from the task fields, or ActionError. Nothing is created or run."""
    name = meta.get("target", "")
    if not NAME_RE.fullmatch(name):
        raise ActionError("target must be the new session's name: 1-40 characters from A-Z a-z 0-9 space _ -, starting with a letter or digit")
    if not str(body).strip():
        raise ActionError("a start task needs the first prompt as the task text")
    if not meta.get("folder", "").strip():
        raise ActionError("folder is required")
    created = new_folder(meta["folder"], cfg)             # a new project folder directly inside start.create_under: made in run(), after every gate
    folder = created or check_folder(meta["folder"], cfg)
    sc = cfg["start"]
    model = meta.get("model") or sc["default_model"]
    effort = meta.get("effort") or sc["default_effort"]
    if model not in sc["models"]:
        raise ActionError("model is not in the allowed list")
    if effort not in sc["efforts"]:
        raise ActionError("effort is not in the allowed list")
    if not _exe_ok(cfg["claude_exe"], "claude.exe"):
        raise ActionError("claude.exe was not found where the config says")
    if not _exe_ok(sc["wt"], "wt.exe"):
        raise ActionError("wt.exe was not found where the config says")
    if not LAUNCH_PY.is_file():
        raise ActionError("bridge/launch.py is missing")
    mode = sc.get("permission_mode")
    mode = mode if isinstance(mode, str) and mode in PERMISSION_MODES else "default"     # anything else (dontAsk, bypassPermissions ...) falls back to manual
    if "mode" in meta:
        # The task's own choice: auto, default or manual, exactly. The config is the ceiling: a task can ask for auto only
        # when the config's own mode is auto, and for manual unless the config says plan (plan is stricter than manual).
        # A task can never choose plan, acceptEdits or anything else. launch.mode_allowed has the same rule for the spec.
        asked = meta["mode"]
        if not isinstance(asked, str) or asked not in TASK_MODES:
            raise ActionError(MODE_TEXT)
        if mode == "plan":
            raise ActionError(MODE_PLAN_TEXT)
        if asked == "auto" and mode != "auto":
            raise ActionError(MODE_CEILING_TEXT)
        mode = asked
    rs = meta.get("replace_stuck")
    if rs is not None and rs not in ("true", "false"):
        raise ActionError("replace_stuck must be true or false")
    return {"name": name, "folder": folder, "model": model, "effort": effort, "claude_exe": os.path.normpath(cfg["claude_exe"]),
            "wt": os.path.normpath(sc["wt"]), "permission_mode": mode, "replace_stuck": rs == "true", "create": bool(created)}


def build_argv(p, spec_path, python=None):
    """The wt command line. `spec_path` is the only task-related path; the prompt is not on it. launch.py runs in isolated mode (`-I`):
    no script folder or user site on sys.path, no PYTHON* variables."""
    argv = [p["wt"], "-w", "new", "new-tab", "--title", p["name"], "-d", p["folder"], python or sys.executable, "-I", str(LAUNCH_PY), str(spec_path)]
    for a in argv:
        if ";" in a or re.search(r"[\x00-\x1f]", a):
            raise ActionError("a path contains a character wt.exe would read as a command separator")
    return argv


def spec_dict(rid, p, prompt_file):
    d = {"id": rid, "folder": p["folder"], "model": p["model"], "effort": p["effort"], "name": p["name"],
         "claude_exe": p["claude_exe"], "prompt_file": str(prompt_file), "permission_mode": p["permission_mode"]}
    if p.get("replace_stuck"):
        d["replace_stuck"] = "true"
    return d


def _write_new(path, text):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "wb") as f:
        f.write(text.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


def resume_spec_dict(rid, p, prompt_file, session_id):
    """The spec of a RESUME window (send, resume lane): no model, no effort, no permission mode (the session keeps its own saved mode and
    its project's rules). launch.py accepts exactly these eight keys for a resume spec: the first six plus `resume_mode` (the closed
    set restore / manual, config send.resume_mode) and `account_dir` (the main account's folder, which launch.py compares with its own
    config before it looks for a live pid file there)."""
    return {"id": rid, "folder": p["folder"], "name": p["name"], "claude_exe": p["claude_exe"], "prompt_file": str(prompt_file),
            "resume": str(session_id).lower(), "resume_mode": p.get("resume_mode", "restore"), "account_dir": p["account_dir"]}


def write_and_launch(bridge, rid, p, make_spec, prompt_text):
    """The ONE place that writes logs/bridge-starts/<id>.json + <id>.prompt.txt (never overwriting) and opens the visible window with
    `wt.exe -w new new-tab ... python -I launch.py <spec>` (start and the send resume lane both end here). `make_spec(prompt_path)` returns
    the spec dict. The caller has done every check: nothing is written before this call. None when the window was launched, else
    (status, fixed text) of the failure."""
    d = Path(bridge.logs_dir) / STARTS_DIRNAME
    try:
        d.mkdir(parents=True, exist_ok=True)
        if os.path.islink(d) or not inside(d, bridge.logs_dir):
            return "failed", "Failed: the start folder is not usable."
        spec_path, prompt_path = d / f"{rid}.json", d / f"{rid}.prompt.txt"
        argv = build_argv(p, spec_path)
        _write_new(prompt_path, prompt_text)
        _write_new(spec_path, json.dumps(make_spec(prompt_path), indent=1) + "\n")
    except ActionError as e:
        return "failed", f"Failed: {e}."
    except FileExistsError:
        return "failed", "Failed: start files for this id already exist."
    except OSError as e:
        return "failed", f"Failed: could not write the start files ({type(e).__name__})."
    try:
        bridge.launch(argv, env=procs.clean_env(), cwd=None, wait=False)
    except Exception as e:
        return "failed", f"Failed: the window could not be opened ({type(e).__name__})."
    return None


FOLDER_BUSY = "a session is already running in that folder ({name}); send to it instead of starting a second one"
FOLDER_UNKNOWN = "the bridge could not tell whether a session is already running in that folder"


def folder_conflict(cfg, folder, alive=None):
    """One session per folder: (state, text). state "none" (text None: nothing runs there, the start may go on), "live" (text FOLDER_BUSY with
    the session's name rendered by status.session_field, or its folder's last part when it has no name) or "unknown" (liveness data could not
    be read: text FOLDER_UNKNOWN). Reads every configured account's sessions folder (status.folder_liveness); starts and sends nothing."""
    try:
        state, sess = status_mod.folder_liveness(cfg, folder, alive)
    except Exception:
        state, sess = "unknown", None
    if state == "live":
        name = (sess or {}).get("name") or status_mod._leaf((sess or {}).get("cwd") or folder)
        return "live", FOLDER_BUSY.format(name=status_mod.session_field(name))
    if state == "unknown":
        return "unknown", FOLDER_UNKNOWN
    return "none", None


REPLACED_NOTE = ("Note: the session already open in that folder was not working (idle, waiting, or asking for /clear), so a fresh one was "
                 "started beside it (replace_stuck). The old window is still open: close it when you are back.")
STUCK_WORKING = ("a session in that folder is working right now; replace_stuck only starts beside a session that is NOT working. Send to it "
                 "instead, or try again when it stops")


def folder_not_working(cfg, folder, now=None, alive=None):
    """True only when discovery works and every running session whose real cwd is `folder` is NOT working (session_state: idle, needs input,
    or asking for /clear). Any doubt (discovery raised, no matching session found) is False. Reads only."""
    want = os.path.normcase(os.path.realpath(str(folder))).rstrip("\\/")
    try:
        sessions, _counts = status_mod.collect(cfg, now, alive, reports=True, cap=False)
    except Exception:
        return False
    here = [s for s in sessions if str(s.get("state")) == "running"
            and os.path.normcase(os.path.realpath(str(s.get("cwd") or ""))).rstrip("\\/") == want]
    return bool(here) and all(status_mod.session_state(s) != "working" for s in here)


OPENING_BUSY = "a session is being opened in that folder; wait and send to it instead of starting a second one"
OPENING_BUSY_RESUME = "a session is being opened in that folder"


def opening_key(folder):
    """The key of a folder in the state file's opening records: normcase(realpath(folder))."""
    return os.path.normcase(os.path.realpath(str(folder)))


MAX_WORKING_TEXT = ("{n} sessions are working now and the limit is {m} (start.max_working); nothing was started. "
                    "Queue it again when one finishes, or raise start.max_working in config/bridge.json.")
WORKING_UNKNOWN_NOTE = "Note: the working-session count could not be read, so the limit start.max_working was not checked."


def working_count(cfg, now=None, alive=None):
    """(count, known): how many sessions the bridge sees as working right now. Same discovery (`status.collect`: every configured account,
    allowlist and hidden-folder rules, no cap) and the same test as `status` / `status-digest` (`status.session_state(s) == "working"`); no
    second definition. `known` is False only when discovery raised. (Skipped files are not a trigger: `collect` also counts unrelated closed transcripts as
    skipped, and it cannot cheaply tell a skipped LIVE session file apart, so that signal is not used.) Reads only."""
    try:
        sessions, _counts = status_mod.collect(cfg, now, alive, reports=False, cap=False)
        return sum(status_mod.session_state(s) == "working" for s in sessions), True
    except Exception:
        return 0, False


def run(bridge, rid, now, meta, body, p):
    """(status, text). The origin check is looked at here too (defence in depth: core runs it before calling, and a direct call without the
    origin fact is `failed` with no launch). Then the rate limit slot is taken (and counts even when a later step fails). Every result
    that follows a launch attempt ends with the session status lines (working, or failed when the action itself failed)."""
    if not origin_mod.passed(bridge):
        return "failed", origin_mod.NOT_PASSED
    try:
        procs.sender_of(bridge)                              # sender known BEFORE any slot or claim is taken
    except ValueError:
        return "failed", procs.NO_SENDER
    state, text = folder_conflict(bridge.cfg, p["folder"], bridge.alive)        # after the origin check, BEFORE the start slot is taken
    replaced = False
    if state == "live" and p.get("replace_stuck"):          # a stuck window must not block an unattended night
        if not folder_not_working(bridge.cfg, p["folder"], None, bridge.alive):
            return "needs-owner", STUCK_WORKING
        text, replaced = None, True
    if text:
        return "needs-owner", text
    gate = bridge.gate
    key = opening_key(p["folder"])
    if gate.opening_busy(key):                           # a start or resume for this folder was claimed in the last 180 s (no slot is taken)
        return "needs-owner", OPENING_BUSY
    guard = loopguard.check(bridge, "start", key, p["folder"], body)      # the loop guard: the same start message for the same folder again and again
    if guard:
        return guard
    working, known = working_count(bridge.cfg, None, bridge.alive)        # the cap on sessions working at once: BEFORE the slot, fixed text
    limit = bridge.cfg["start"]["max_working"]
    if working >= limit:
        return "needs-owner", MAX_WORKING_TEXT.format(n=working, m=limit)
    why = gate.take_slot("starts", bridge.cfg["start"]["max_per_hour"])
    if why:
        return "needs-owner", why
    if not gate.claim_opening(key):                      # written BEFORE the launch; StateError (cannot be written) = no launch (core: needs-owner)
        return "needs-owner", OPENING_BUSY
    made = ""
    if p.get("create"):                                  # only now, with the slot and the claim taken: one new folder, then the full folder check again
        try:
            p = dict(p, folder=create_folder(p["folder"], bridge.cfg))
        except ActionError:
            return "failed", "the new folder could not be created\n\n" + status_mod.result_lines("failed")
        made = "The folder is new: the bridge created it (empty). "
    err = write_and_launch(bridge, rid, p, lambda prompt_path: spec_dict(rid, p, prompt_path),
                           procs.wrap_message(rid, body, sender=procs.sender_of(bridge)))
    if err:
        return err[0], err[1] + "\n\n" + status_mod.result_lines("failed")
    return "done", (f"Started session '{p['name']}' in {p['folder']} ({p['model']}, {p['effort']}); window opened. {made}"
                    f"The bridge cannot know more than that. Ask for status later to see whether the session is running.\n\n"
                    + ("" if known else WORKING_UNKNOWN_NOTE + "\n\n") + (REPLACED_NOTE + "\n\n" if replaced else "")
                    + status_mod.result_lines("working"))
