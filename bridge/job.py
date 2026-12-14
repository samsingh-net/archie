"""The `job` and `job-stop` actions: unattended overnight work that runs HEADLESS (`claude -p`, no window, nothing on screen to get stuck on).

`run` (inside the bridge's poll; it never waits for claude) checks everything, writes logs/bridge-jobs/<id>/{spec.json, brief.md, state.json}
and starts the detached runner `python -m bridge.jobrun <spec.json>` (bridge/jobrun.py), which owns the job from then on: segments of `claude -p`,
a handoff file in the job's folder, a fresh session when the context fills up, and a final report in the vault results folder.
A task file is never an approval for anything: the session's prompt carries the bridge's wrapper line and the job rules (see jobrun.py).

This module also has the status section ("Headless jobs:"), the stop flag and the two command-line helpers (`python -m bridge jobs`, `job-stop`).
Config section "job": see DEFAULTS / BOUNDS. The action itself is off unless actions.job is true."""
import os
import re
import sys
import time
from pathlib import Path

from . import jobrun
from . import launch as launch_mod
from . import origin as origin_mod
from . import procs
from . import send as send_mod
from . import start as start_mod
from . import status as status_mod

REPO = Path(__file__).resolve().parent.parent
JOBS_DIRNAME = jobrun.JOBS_DIRNAME
ID_RE = jobrun.ID_RE
BOUNDS = jobrun.BOUNDS
MODES = jobrun.MODES
DEFAULTS = dict(jobrun.DEFAULTS)
DAY_S = 86400.0
HEARTBEAT_STALE_S = 300.0              # a "running" job whose heartbeat is older than this (or whose runner pid is dead) is stale
RECENT_S = DAY_S                       # finished jobs are listed in the status report for this long
HELP_TIMEOUT_S = 30
HELP_MAX_CHARS = 400_000
STATE_FILES_MAX = 400                  # job folders looked at (newest first): a pile of old ones must not slow the poll

VAULT_TEXT = "the job's folder is the vault or inside it; a headless job never runs there. Nothing was started"
RESULT_EXISTS_TEXT = "a result file for this job's final report ({jid}-job.md) already exists; nothing was started"
NO_EXE = "claude.exe was not found where the config says"
VERSION_TEXT = ("this Claude Code version has not been checked for headless jobs: `claude --version` or `claude --help` did not confirm every "
                "option a job uses")
MAX_RUNNING_TEXT = "{n} headless job(s) are running now and the limit is {m} (job.max_running); nothing was started. Queue it again when one ends."
MAX_PER_DAY_TEXT = "{n} headless jobs were started in the last 24 hours and the limit is {m} (job.max_per_day); nothing was started."
DUPLICATE_TEXT = "a job with this id already exists; nothing was started or changed"
JOB_IN_FOLDER_TEXT = "a headless job ({jid}) is already running in that folder; nothing was started"
UNKNOWN_JOB_TEXT = "Failed: no job with that id."
MODE_CEILING_TEXT = "the job's permission mode is not allowed by the config's start.permission_mode"
STALE_STOP_TEXT = ("The stop flag for job {jid} was written, but its runner is gone, so nothing was killed and nothing will read the flag. If a claude "
                   "process of the job is still running, the owner ends it in Task Manager.")
STATE_UNUSABLE_TEXT = "Failed: the job folder could not be written ({cls}); nothing was started."


def normalise(raw):
    """The job section of the config: every value is checked, a bad or missing one is the safe default (integers inside BOUNDS; the permission
    mode from the closed set auto / manual / acceptEdits, never dontAsk or bypassPermissions)."""
    cfg = dict(DEFAULTS)
    if not isinstance(raw, dict):
        return cfg
    for k, (lo, hi) in BOUNDS.items():
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            cfg[k] = v
    v = raw.get("permission_mode")
    if isinstance(v, str) and v in MODES:
        cfg["permission_mode"] = v
    if isinstance(raw.get("allow_mcp"), bool):          # False (the default) = --strict-mcp-config: the job session has no MCP servers
        cfg["allow_mcp"] = raw["allow_mcp"]
    return cfg


def _jobcfg(cfg):
    """cfg["job"] re-checked (a hand-made cfg in a test or a direct call may miss keys): always a complete, valid dict."""
    return normalise(cfg.get("job") if isinstance(cfg, dict) else None)


def effective_mode(cfg):
    """The permission mode a job runs in: the config's job.permission_mode when start.permission_mode allows it (launch.mode_allowed), else
    manual when that is allowed, else None (the job cannot run). Never above the start ceiling."""
    want = _jobcfg(cfg)["permission_mode"]
    ceiling = cfg["start"].get("permission_mode")
    if launch_mod.mode_allowed(want, ceiling):
        return want
    if launch_mod.mode_allowed("manual", ceiling):
        return "manual"
    return None


def required_flags(cfg=None):
    """Every long flag a job always passes to claude.exe (jobrun.REQUIRED_FLAGS, plus --strict-mcp-config unless job.allow_mcp is true);
    `claude --help` must list all of them."""
    return jobrun.required_flags(bool(_jobcfg(cfg)["allow_mcp"]) if isinstance(cfg, dict) else False)


def logs_root(logs_dir=None):
    return Path(logs_dir) if logs_dir else REPO / "logs"


def jobs_dir(logs_dir=None):
    return logs_root(logs_dir) / JOBS_DIRNAME


# ------------------------------------------------------------------------------------------------------------------ job folders
def _job_dirs(logs_dir=None):
    """[(id, folder path, state dict)] for every readable job folder, newest first. A bad folder is skipped."""
    root = jobs_dir(logs_dir)
    out = []
    try:
        names = [e for e in os.scandir(root) if e.is_dir(follow_symlinks=False) and ID_RE.fullmatch(e.name)]

        def mtime(e):
            try:
                return e.stat().st_mtime
            except OSError:
                return 0.0
        names.sort(key=mtime, reverse=True)
        names = names[:STATE_FILES_MAX]                       # the cap comes BEFORE any state file is read: newest folders first
    except OSError:
        return out
    for e in names:
        st = jobrun.read_json(os.path.join(e.path, "state.json"))
        if st is None:
            continue
        out.append((e.name, e.path, st))
    out.sort(key=lambda x: _num(x[2].get("created"), 0.0), reverse=True)
    return out


def _num(v, default=None):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v == v else default


def _pid(v):
    return v if isinstance(v, int) and not isinstance(v, bool) and v > 0 else None


def _stale(st, cfg, now, alive=None):
    """A job that says it is starting or running, but whose runner is gone: its recorded runner pid is not alive, or its heartbeat (the state
    file's `heartbeat`, else `updated`) is older than HEARTBEAT_STALE_S."""
    if st.get("state") not in ("starting", "running"):
        return False
    rp = _pid(st.get("runner_pid"))
    if rp is not None and not (alive or status_mod.pid_alive)(rp):
        return True
    return now - _beat(st) > HEARTBEAT_STALE_S


def _beat(st):
    return _num(st.get("heartbeat"), _num(st.get("updated"), _num(st.get("created"), 0.0)))


def _claude_alive(st, alive=None):
    p = _pid(st.get("pid"))
    return p is not None and bool((alive or status_mod.pid_alive)(p))


def _live_jobs(cfg, now, logs_dir, alive=None):
    """Jobs that count as running (not stale)."""
    return [(jid, d, st) for jid, d, st in _job_dirs(logs_dir) if st.get("state") in ("starting", "running") and not _stale(st, cfg, now, alive)]


def write_stop_flag(logs_dir, jid):
    """Write the stop flag of a known job. Returns the job's state dict (None when there is no such job). The runner reads the flag within a few
    seconds, kills the claude process tree and ends the job."""
    if not isinstance(jid, str) or not ID_RE.fullmatch(jid):
        return None
    d = jobs_dir(logs_dir) / jid
    st = jobrun.read_json(str(d / "state.json"))
    if st is None or os.path.islink(d):
        return None
    if st.get("state") in ("starting", "running"):
        with open(d / "stop", "w", encoding="utf-8", newline="\n") as f:
            f.write("stop\n")
    return st


# ------------------------------------------------------------------------------------------------------------------ parse
def parse(cfg, meta, body):
    """dict(folder, name, model, effort, hours, replace_stuck, mode, notes) from the task fields, or ActionError. Nothing is created or run."""
    tid = meta.get("id", "")
    if not ID_RE.fullmatch(tid):
        raise start_mod.ActionError("the task id is too long for a job (at most 58 characters from A-Z a-z 0-9 _ -)")
    if tid.lower().endswith("-job"):
        raise start_mod.ActionError("a job task id may not end in -job (the final report is named <id>-job.md)")
    if not str(body).strip():
        raise start_mod.ActionError("a job task needs the brief as the task text")
    if not str(meta.get("folder", "")).strip():
        raise start_mod.ActionError("folder is required")
    folder = start_mod.check_folder(meta["folder"], cfg)
    name = meta.get("target", "") or "Job"
    if not start_mod.NAME_RE.fullmatch(name):
        raise start_mod.ActionError("target must be the job's name: 1-40 characters from A-Z a-z 0-9 space _ -, starting with a letter or digit")
    sc, jc = cfg["start"], _jobcfg(cfg)
    model = meta.get("model") or sc["default_model"]
    effort = meta.get("effort") or sc["default_effort"]
    if model not in sc["models"]:
        raise start_mod.ActionError("model is not in the allowed list")
    if effort not in sc["efforts"]:
        raise start_mod.ActionError("effort is not in the allowed list")
    notes = []
    hours = jc["max_hours"]
    if "hours" in meta:
        h = meta["hours"]
        if not isinstance(h, str) or not re.fullmatch(r"\d{1,3}", h.strip()) or int(h) < 1:
            raise start_mod.ActionError("hours must be a whole number of 1 or more")
        if int(h) < hours:
            hours = int(h)
        elif int(h) > hours:
            notes.append(f"Note: hours was lowered to the config's limit of {hours} (job.max_hours).")
    rs = meta.get("replace_stuck")
    if rs is not None and rs not in ("true", "false"):
        raise start_mod.ActionError("replace_stuck must be true or false")
    mode = effective_mode(cfg)
    if mode is None:
        raise start_mod.ActionError(MODE_CEILING_TEXT)
    if mode != jc["permission_mode"]:
        notes.append(f"Note: the job runs in permission mode {mode}, because the config's start.permission_mode does not allow {jc['permission_mode']}.")
    return {"folder": folder, "name": name, "model": model, "effort": effort, "hours": hours, "replace_stuck": rs == "true", "mode": mode,
            "notes": notes}


# ------------------------------------------------------------------------------------------------------------------ the CLI check
def version_blocked(bridge, cfg):
    """None when the installed Claude Code is not older than send.VERSION_MIN and `claude --help` lists EVERY flag a job always passes
    (required_flags); else VERSION_TEXT. The answer is kept per Bridge object and version. Never raises."""
    try:
        v = send_mod.cli_version(bridge, cfg)
        vt = send_mod._vtuple(v) if v else None
        if vt is None or vt < send_mod.VERSION_MIN:
            return VERSION_TEXT
        cache = getattr(bridge, "_job_help", None)
        if cache is None:
            cache = bridge._job_help = {}
        v = (v, bool(_jobcfg(cfg)["allow_mcp"]))
        if v not in cache:
            ok = False
            try:
                res = bridge.launch([cfg["claude_exe"], "--help"], env=procs.minimal_env(), cwd=None, stdin_text=None, wait=True,
                                    timeout=HELP_TIMEOUT_S, no_window=True)
                text = str(res.stdout)[:HELP_MAX_CHARS]
                ok = bool(not res.timed_out and res.returncode == 0 and text
                          and jobrun.flags_listed(text, required_flags(cfg)) == set(required_flags(cfg)))
            except Exception:
                ok = False
            cache[v] = ok
        return None if cache[v] else VERSION_TEXT
    except Exception:
        return VERSION_TEXT


# ------------------------------------------------------------------------------------------------------------------ run
def _python_path():
    """The site-packages folders of the bridge's own Python (the runner imports the same packages as the bridge)."""
    keep = [p for p in sys.path if p and "site-packages" in p.replace("\\", "/").lower() and os.path.isdir(p)]
    return os.pathsep.join(dict.fromkeys(keep))


def _write_new(path, text):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "wb") as f:
        f.write(text.encode("utf-8"))
        f.flush()
        os.fsync(f.fileno())


DEAD_RUNNER_TEXT = ("the job's runner stopped without finishing (killed or crashed); the handoff file may be out of date")


def report_dead_runners(bridge, cfg, now):
    """For every stale job (runner gone) that has no final report yet: write `<id>-job.md` once (status failed) and leave a `reported` flag file
    in the job folder. Only called from `run` (never from the read-only status report). Every error is swallowed."""
    try:
        from . import core
        results = core.resolve_paths(cfg)["results"]
        logs = Path(bridge.logs_dir)
        for jid, d, st in _job_dirs(logs):
            try:
                if not _stale(st, cfg, now, bridge.alive) or os.path.exists(os.path.join(d, "reported")):
                    continue
                if not os.path.lexists(os.path.join(results, f"{jid}-job.md")):
                    body = DEAD_RUNNER_TEXT + "." + (f"\n\nHandoff file: {st['handoff']}" if isinstance(st.get("handoff"), str) else "")
                    core.write_result(results, f"{jid}-job", "failed", "job", body, now)
                with open(os.path.join(d, "reported"), "w", encoding="utf-8") as f:
                    f.write("reported\n")
            except Exception:
                continue
    except Exception:
        pass


def run(bridge, rid, now, meta, body, params):
    """(status, text). Every refusal is a fixed text, launches nothing and writes no job folder (a duplicate id leaves the existing one as it
    is). On success: the job folder is written, the runner is started detached, and the result says where everything is."""
    if not origin_mod.passed(bridge):
        return "failed", origin_mod.NOT_PASSED
    try:
        sender = procs.sender_of(bridge)
    except ValueError:
        return "failed", procs.NO_SENDER
    cfg = bridge.cfg
    jc = _jobcfg(cfg)
    report_dead_runners(bridge, cfg, now)
    if not start_mod._exe_ok(cfg["claude_exe"], "claude.exe"):
        return "needs-owner", NO_EXE
    logs = Path(bridge.logs_dir)
    jdir = jobs_dir(logs) / rid
    if os.path.lexists(jdir):
        return "needs-owner", DUPLICATE_TEXT
    folder = params["folder"]
    if jobrun.in_vault(folder, cfg["vault"]):
        return "needs-owner", VAULT_TEXT
    try:
        from . import core
        if os.path.lexists(os.path.join(core.resolve_paths(cfg)["results"], f"{rid}-job.md")):
            return "needs-owner", RESULT_EXISTS_TEXT.format(jid=rid)
    except Exception:
        pass                                   # the results folder cannot be resolved: the bridge itself would not be running
    why = version_blocked(bridge, cfg)
    if why:
        return "needs-owner", why
    account_dir = cfg["accounts"][0]["dir"]
    why = launch_mod.settings_refusal(account_dir, folder)
    if why:
        return "needs-owner", f"Refused: {why}."
    state, text = start_mod.folder_conflict(cfg, folder, bridge.alive)
    replaced = False
    if state == "live" and params.get("replace_stuck"):
        if not start_mod.folder_not_working(cfg, folder, None, bridge.alive):
            return "needs-owner", start_mod.STUCK_WORKING
        text, replaced = None, True
    if text:
        return "needs-owner", text
    alive = bridge.alive or status_mod.pid_alive
    live = _live_jobs(cfg, now, logs, alive)
    for jid, _d, st in _job_dirs(logs):                       # a job's folder is busy while its runner is alive, or its claude process still is
        if st.get("state") in ("starting", "running") and st.get("folder") \
                and os.path.normcase(os.path.realpath(str(st["folder"]))) == os.path.normcase(os.path.realpath(folder)) \
                and (not _stale(st, cfg, now, alive) or _claude_alive(st, alive)):
            return "needs-owner", JOB_IN_FOLDER_TEXT.format(jid=jid)
    if len(live) >= jc["max_running"]:
        return "needs-owner", MAX_RUNNING_TEXT.format(n=len(live), m=jc["max_running"])
    today = [1 for _j, _d, st in _job_dirs(logs) if now - _num(st.get("created"), 0.0) < DAY_S]
    if len(today) >= jc["max_per_day"]:
        return "needs-owner", MAX_PER_DAY_TEXT.format(n=len(today), m=jc["max_per_day"])
    handoff = os.path.join(folder, f"HANDOFF-job-{rid}.md")
    spec = {"id": rid, "folder": folder, "model": params["model"], "effort": params["effort"], "name": params["name"],
            "claude_exe": os.path.normpath(cfg["claude_exe"]), "account_dir": os.path.normpath(account_dir), "permission_mode": params["mode"],
            "sender": sender, "created": now, "handoff": handoff, "max_hours": params["hours"], "max_runs": jc["max_runs"],
            "max_turns": jc["max_turns"], "run_timeout_s": jc["run_timeout_s"], "context_tokens": jc["context_tokens"]}
    state0 = {"id": rid, "name": params["name"], "folder": folder, "state": "starting", "created": now, "updated": now, "started": None, "run": 0,
              "sessions": 0, "context": None, "marker": None, "reason": "", "handoff": handoff}
    spec_path = jdir / "spec.json"
    try:
        os.makedirs(jobs_dir(logs), exist_ok=True)
        os.mkdir(jdir)
    except FileExistsError:
        return "needs-owner", DUPLICATE_TEXT
    except OSError as e:
        return "failed", STATE_UNUSABLE_TEXT.format(cls=type(e).__name__)
    try:
        import json
        _write_new(str(jdir / "brief.md"), str(body))
        _write_new(str(spec_path), json.dumps(spec, indent=1) + "\n")
        jobrun.write_json_atomic(str(jdir / "state.json"), state0)
    except OSError as e:
        return "failed", STATE_UNUSABLE_TEXT.format(cls=type(e).__name__)
    env = procs.minimal_env()
    pp = _python_path()
    if pp:
        env["PYTHONPATH"] = pp
    try:
        bridge.launch([sys.executable, "-m", "bridge.jobrun", str(spec_path)], env=env, cwd=str(REPO), wait=False, no_window=True)
    except Exception as e:
        state0.update({"state": "failed", "reason": f"the runner could not be started ({type(e).__name__})", "finished": now})
        try:
            jobrun.write_json_atomic(str(jdir / "state.json"), state0)
        except OSError:
            pass
        return "failed", f"Failed: the job runner could not be started ({type(e).__name__}).\n\n" + status_mod.result_lines("failed")
    lines = [f"Started headless job {rid} ({params['name']}) in {folder} ({params['model']}, {params['effort']}, permission mode {params['mode']}). "
             f"No window was opened: it runs as `claude -p` in the background.",
             "",
             f"- limits: up to {params['hours']} hour(s), {jc['max_runs']} fresh sessions, a fresh session at about {jc['context_tokens']} tokens of context",
             f"- handoff file (written by the job's own session, inside the job's folder): {handoff}",
             f"- final report: the results folder, as {rid}-job.md, when the job ends",
             f"- progress: ask for status (\"Headless jobs\"), or read logs/bridge-jobs/{rid}/state.json",
             f"- to stop it: a `job-stop` task with `job: {rid}`, or `python -m bridge job-stop {rid}`"]
    if replaced:
        lines += ["", start_mod.REPLACED_NOTE]
    for n in params.get("notes", ()):
        lines += ["", n]
    lines += ["", "The bridge cannot know more than that the runner was started.", "", status_mod.result_lines("working")]
    return "done", "\n".join(lines)


# ------------------------------------------------------------------------------------------------------------------ job-stop
def parse_stop(cfg, meta, body):
    jid = meta.get("job", "")
    if not ID_RE.fullmatch(jid or ""):
        raise start_mod.ActionError("job must be a job id (1-58 characters from A-Z a-z 0-9 _ -)")
    return {"job": jid}


def run_stop(bridge, rid, now, meta, body, params):
    if not origin_mod.passed(bridge):
        return "failed", origin_mod.NOT_PASSED
    jid = params["job"]
    try:
        st = write_stop_flag(bridge.logs_dir, jid)
    except OSError as e:
        return "failed", f"Failed: the stop flag could not be written ({type(e).__name__})."
    if st is None:
        return "failed", UNKNOWN_JOB_TEXT
    if _stale(st, bridge.cfg, now, bridge.alive):
        return "done", STALE_STOP_TEXT.format(jid=jid)
    if st.get("state") in ("starting", "running"):
        return "done", (f"Stop requested for job {jid}. The runner sees the flag within a few seconds, ends the claude process and writes the "
                        f"final report ({jid}-job.md) to the results folder. The handoff file shows where the job got to.")
    return "done", f"Job {jid} had already ended (state: {status_mod._word(st.get('state', 'unknown'), 20)}); nothing was changed."


# ------------------------------------------------------------------------------------------------------------------ status
def _ago(now, t):
    t = _num(t)
    if t is None:
        return "unknown"
    m = max(0, int((now - t) // 60))
    return f"{m} min ago" if m < 120 else f"{m // 60} h ago"


def _first_sentence(text, n=160):
    t = " ".join(str(text or "").split())
    i = t.find(". ")
    t = t[:i + 1] if 0 <= i < n else t[:n]
    return t


def _line(jid, st, cfg, now, alive=None):
    state = st.get("state")
    name = status_mod.session_field(st.get("name") or jid)
    folder = status_mod.session_field(status_mod._leaf(st.get("folder") or ""))
    runs = int(_num(st.get("run"), 0))
    sessions = int(_num(st.get("sessions"), 0))
    max_runs = _jobcfg(cfg)["max_runs"]
    ctx = _num(st.get("context"))
    parts = [f"- job {jid} {name} in {folder}: "]
    if _stale(st, cfg, now, alive):
        cp = _pid(st.get("pid"))
        parts.append(f"stale (runner gone; claude pid {cp} still running: the owner ends it in Task Manager)" if _claude_alive(st, alive) else "stale (runner gone)")
    elif state in ("starting", "running"):
        parts.append(str(state))
    else:
        parts.append(f"{status_mod._word(state, 20)} {_ago(now, st.get('finished') or st.get('updated'))}")
    parts.append(f", run {runs}, fresh session {sessions} of {max_runs}, started {_ago(now, st.get('started') or st.get('created'))}")
    if ctx is not None:
        parts.append(f", last context {int(ctx)} tokens")
    if state in jobrun.FINISHED and st.get("reason"):
        parts.append(f"; outcome: {status_mod.session_field(_first_sentence(st.get('reason')))}")
    return "".join(parts)


def status_lines(cfg, now, logs_dir=None, alive=None):
    """A "Headless jobs:" section: every running job (stale ones marked) and every job that ended in the last 24 hours. [] when there is none.
    Names and folders come from the task file, so they go through status.session_field. Never raises: a bad job folder is skipped."""
    try:
        lines = []
        for jid, _d, st in _job_dirs(logs_dir):
            try:
                state = st.get("state")
                if state in ("starting", "running"):
                    if _stale(st, cfg, now, alive) and now - _beat(st) > RECENT_S:      # a dead runner is shown for 24 h after its last heartbeat
                        continue
                elif state in jobrun.FINISHED and now - _num(st.get("finished"), _num(st.get("updated"), 0.0)) <= RECENT_S:
                    pass
                else:
                    continue
                lines.append(_line(jid, st, cfg, now, alive))
            except Exception:
                continue
        return ["Headless jobs:"] + lines if lines else []
    except Exception:
        return []


def cli_list(cfg, out=print, logs_dir=None, clock=None):
    """`python -m bridge jobs`: the same lines as the status report's section."""
    lines = status_lines(cfg, (clock or time.time)(), logs_dir)
    for ln in lines or ["no headless jobs running or ended in the last 24 hours"]:
        out(ln)
    return 0


def cli_stop(cfg, job_id, out=print, logs_dir=None, clock=None):
    """`python -m bridge job-stop <id>`: write the stop flag of a running job (the runner does the rest)."""
    try:
        st = write_stop_flag(logs_dir, job_id)
    except OSError as e:
        out(f"the stop flag could not be written ({type(e).__name__})")
        return 1
    if st is None:
        out("no job with that id")
        return 1
    if _stale(st, cfg, (clock or time.time)()):
        out(STALE_STOP_TEXT.format(jid=job_id))
    elif st.get("state") in ("starting", "running"):
        out(f"stop requested for job {job_id}; the runner ends it within a few seconds")
    else:
        out(f"job {job_id} had already ended; nothing was changed")
    return 0
