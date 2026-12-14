"""Stand-alone launcher for a session started by the Archie Bridge. Run by wt.exe inside the new terminal tab:

    python -I bridge\\launch.py <spec file>

Python standard library only, no imports from the rest of the bridge. It trusts nothing in the spec: the spec file must be a
regular file of at most 64 KB inside <repo>\\logs\\bridge-starts, every field is checked again against the same rules and closed sets the
bridge uses (config/bridge.json for the model and effort lists, the folder allowlist and the ignore strings), and claude.exe must be the
config's own claude_exe. The first prompt is read from the prompt file named by the spec; it must start with the bridge's fixed wrapper
line. claude is run with an argv list (shell=False) and waited for, so the tab stays open while the session lives. Nothing is ever
passed through a shell.

A spec is either a START spec (the eight SPEC_KEYS: a new session with model, effort and permission mode) or a RESUME spec (the eight
RESUME_KEYS, from the send resume lane: `claude --resume <uuid> <prompt>`, plus `--permission-mode manual` only when the spec's resume_mode
is "manual"; with "restore" the session keeps its own saved permission mode). A spec with any other key set, or any value containing
"--dangerously", is refused.

Right before claude is started, a resume is refused (nothing started, one line printed) when a live pid file in the main
account's sessions folder names the session, or one cannot be checked, or `permissions.defaultMode` is "bypassPermissions" in the user
settings file or in the folder's `.claude/settings.json` or `.claude/settings.local.json`. Only that one key is read from those files; nothing
of their content is ever printed or copied.

One session per folder: right before claude is started for a START spec, it is refused (nothing started, one line printed) when a live pid file in
ANY configured account's sessions folder has the same real cwd as the folder, or when that cannot be told (start_guards). A RESUME spec
is refused the same way when ANOTHER session is live in the folder (resume_guards), and both kinds take the per-folder opening lock
logs/bridge-opening-<16 hex>.lock (O_EXCL, left in place, replaced when older than 180 s) last, so two launches for one folder within 180 s cannot
both start claude (a pid file only appears seconds after a window opens)."""
import json
import os
import re
import stat
import subprocess
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(REPO, "config", "bridge.json")
SPEC_MAX = 64 * 1024
PROMPT_MAX_BYTES = 40 * 1024
PROMPT_CAP = 16000
WRAPPER_PREFIXES = ("This message was sent by chat Archie through the Archie Bridge",         # the same tuple as procs.WRAPPER_PREFIXES (a test checks it)
                    "This message was sent by Discord Archie through the Archie Bridge",
                    "This message was sent by Scout through the Archie Bridge")
ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,39}")
WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,30}")
BAD_FOLDER_CHARS = re.compile(r"[\x00-\x1f\x7f\"';&|<>%^`$]")
DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]")
DROP_PREFIXES = ("CLAUDE_", "CLAUDECODE", "ANTHROPIC_", "ARCHIE_")
DROP_NAMES = ("CLAUDE_CONFIG_DIR", "CLAUDE_ENV_FILE", "NODE_OPTIONS", "PYTHONPATH", "PYTHONHOME")
DEFAULT_CLAUDE = "C:\\Users\\alex\\.local\\bin\\claude.exe"
DEFAULT_ACCOUNT_DIR = "C:\\Users\\alex\\.claude"
DEFAULT_SPARE_DIR = "C:\\Users\\alex\\.claude-spare"
DEFAULTS = {"models": ["sonnet", "opus", "haiku", "fable"], "efforts": ["low", "medium", "high"], "account_dir": DEFAULT_ACCOUNT_DIR,
            "allowlist": ["D:\\Agents", "C:\\Users\\alex\\sample-app-data", "C:\\Users\\alex\\Claude\\Demo-Vault"],
            "ignore": [".claude-mem", "\\AppData\\", "\\.ssh", "\\.aws", "\\.azure", "\\.gnupg", "\\.kube", "\\.docker", "\\.config\\gh"], "claude_exe": DEFAULT_CLAUDE,
            "deny_exact": ["D:\\Agents"], "deny_inside": ["D:\\Agents\\archie-bridge"]}
SPEC_KEYS = {"id", "folder", "model", "effort", "name", "claude_exe", "prompt_file", "permission_mode"}
REPLACE_KEYS = SPEC_KEYS | {"replace_stuck"}   # a START spec that may open beside an open but NOT working session
# A RESUME spec (the send resume lane) has exactly these keys: no model, no effort, no permission mode (the reopened session keeps its own
# saved mode and its project's rules), the session id to resume, `resume_mode` (the closed set RESUME_MODES) and `account_dir` (must be the
# config's main account folder).
RESUME_KEYS = {"id", "folder", "name", "claude_exe", "prompt_file", "resume", "resume_mode", "account_dir"}
RESUME_MODES = ("restore", "manual")         # "restore": no mode flag (the saved mode and the settings files apply); "manual": --permission-mode manual
SESSION_FILE_RE = re.compile(r"\d+\.json")
MAX_SESSION_JSON = 64 * 1024
MAX_SETTINGS = 1024 * 1024
PID_MAX = 2 ** 31 - 1
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
NEVER_IN_SPEC = "--dangerously"                       # no spec value may carry this, in either kind of spec


def build_claude_argv_flags():
    """The long flags the window launcher (start and the resume lane) can pass to claude.exe; send.required_flags checks them in `--help`."""
    return ("--resume", "--permission-mode", "--model", "--effort", "--name", "--remote-control")
PERMISSION_MODES = ("auto", "default", "manual", "plan", "acceptEdits")      # the closed set; "default" is only an alias of "manual" and is passed as manual; dontAsk and bypassPermissions are refused
FORBIDDEN_PARTS = (".claude", ".git", "hooks", "scripts", "logs", "node_modules", ".venv")


class Refused(Exception):
    pass


def _strs(v, rx=None):
    if not isinstance(v, list):
        return None
    out = [x.strip() for x in v if isinstance(x, str) and x.strip() and (rx is None or rx.fullmatch(x.strip()))]
    return out or None


def load_rules(config_path=None):
    """The closed sets, from config/bridge.json; anything missing or bad falls back to the defaults."""
    rules = {k: list(v) if isinstance(v, list) else v for k, v in DEFAULTS.items()}
    rules["account_dirs"] = [DEFAULT_ACCOUNT_DIR, DEFAULT_SPARE_DIR]
    rules["permission_mode"] = "default"            # the ceiling for a start spec's mode: a config that cannot be read never allows auto
    try:
        with open(config_path or CONFIG, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError, RecursionError):
        return rules
    if not isinstance(raw, dict):
        return rules
    st = raw.get("start") if isinstance(raw.get("start"), dict) else {}
    pm = st.get("permission_mode", "auto")          # the same rule as core.normalise: missing = the code default (auto); a bad value = manual
    rules["permission_mode"] = pm if isinstance(pm, str) and pm in PERMISSION_MODES else "default"
    for key, src in (("models", st.get("models")), ("efforts", st.get("efforts"))):
        v = _strs(src, WORD_RE)
        if v:
            rules[key] = v
    for key in ("deny_exact", "deny_inside"):
        v = _strs(st.get(key))
        if v is not None:
            rules[key] = v
    for key, src in (("allowlist", raw.get("folder_allowlist")), ("ignore", raw.get("ignore_cwd_contains"))):
        v = _strs(src)
        if v is not None:
            rules[key] = v
    ce = raw.get("claude_exe")
    if isinstance(ce, str) and ce.strip():
        rules["claude_exe"] = ce.strip()
    accts = raw.get("accounts")                     # the MAIN account is the first good entry (the same rule as core.normalise)
    if isinstance(accts, list):
        good = [a["dir"].strip() for a in accts
                if isinstance(a, dict) and isinstance(a.get("name"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,20}", a["name"])
                and isinstance(a.get("dir"), str) and a["dir"].strip()
                and not any(p.strip(" .").lower() == "private" for p in re.split(r"[\\/]+", a["dir"]))]
        if good:
            rules["account_dir"] = good[0]
            rules["account_dirs"] = good            # every configured account: the one-session-per-folder check for a start looks at all of them
    return rules


# ------------------------------------------------------------------------------------------------------------------ folder checks
_SEP = re.compile(r"[\\/]+")
_PRIVATE_SHORT = re.compile(r"privat~\d+")
_DRIVE_V = re.compile(r"(?:^|[\\/])\s*v:", re.I)


def _norm(s):
    return str(s).replace("/", "\\").lower()


def _hit(path, ignore):
    parts = [p.split(":")[0].strip(" .").lower() for p in _SEP.split(path)]
    if any(p == "private" or _PRIVATE_SHORT.fullmatch(p) for p in parts):
        return True
    if _DRIVE_V.search(path):
        return True
    squeezed = "\\".join(p.rstrip(". ") for p in _SEP.split(path)).lower()
    n = _norm(path)
    return any(x and (_norm(x) in n or _norm(x) in squeezed) for x in ignore)


def _hidden(path, ignore):
    c = str(path or "")
    if not c.strip() or "\x00" in c or c.lstrip().replace("/", "\\").startswith("\\\\"):
        return True
    if _hit(c, ignore):
        return True
    try:
        real = os.path.realpath(c)
    except (OSError, ValueError):
        return True
    return real.lstrip().startswith(("\\\\", "//")) or _hit(real, ignore)


def _inside(child, parent):
    try:
        c, p = os.path.normcase(os.path.realpath(child)), os.path.normcase(os.path.realpath(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def check_folder(raw, rules):
    raw = raw if isinstance(raw, str) else ""
    if not raw or raw != raw.strip() or BAD_FOLDER_CHARS.search(raw) or not DRIVE_RE.match(raw):
        raise Refused("folder")
    if _hidden(raw, rules["ignore"]) or not os.path.isdir(raw):
        raise Refused("folder")
    real = os.path.realpath(raw)
    if BAD_FOLDER_CHARS.search(real) or not DRIVE_RE.match(real + "\\") or _hidden(real, rules["ignore"]) or not os.path.isdir(real):
        raise Refused("folder")
    if not any(_inside(real, a) for a in rules["allowlist"]):
        raise Refused("folder")
    if any(os.path.normcase(real) == os.path.normcase(os.path.realpath(d)) for d in rules["deny_exact"]):
        raise Refused("folder")
    if any(_inside(real, d) for d in list(rules["deny_inside"]) + [REPO]):
        raise Refused("folder")
    if any(p.rstrip(" .").lower() in FORBIDDEN_PARTS for p in _SEP.split(real) + _SEP.split(raw)):
        raise Refused("folder")
    return real


# ------------------------------------------------------------------------------------------------------------------ spec
def read_spec(spec_arg, repo=None):
    """The validated spec dict, or Refused. The spec must be a regular file below <repo>\\logs\\bridge-starts."""
    repo = repo or REPO
    starts = os.path.join(repo, "logs", "bridge-starts")
    if not isinstance(spec_arg, str) or not spec_arg or "\x00" in spec_arg:
        raise Refused("spec path")
    spec_path = os.path.abspath(spec_arg)
    if not _inside(spec_path, starts) or os.path.normcase(os.path.realpath(os.path.dirname(spec_path))) != os.path.normcase(os.path.realpath(starts)):
        raise Refused("spec outside logs/bridge-starts")
    try:
        st = os.lstat(spec_path)
        import stat as _stat
        if not _stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_size > SPEC_MAX:
            raise Refused("spec file")
        with open(spec_path, "rb") as f:
            spec = json.loads(f.read(SPEC_MAX + 1).decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        raise Refused("spec unreadable")
    if not isinstance(spec, dict) or set(spec) not in (SPEC_KEYS, REPLACE_KEYS, RESUME_KEYS) or not all(isinstance(v, str) for v in spec.values()):
        raise Refused("spec fields")
    if any(NEVER_IN_SPEC in v.lower() for v in spec.values()):
        raise Refused("spec flag")
    return spec, spec_path


def mode_allowed(mode, cfg_mode):
    """True when a start spec's mode is within the config's: the config's own mode ("default" and "manual" are the same), or manual when the
    config's mode is not plan (plan is stricter than manual). So auto, plan and acceptEdits pass only when the config itself says so."""
    def norm(m):
        return "manual" if m == "default" else m
    if not isinstance(mode, str) or not isinstance(cfg_mode, str) or mode not in PERMISSION_MODES or cfg_mode not in PERMISSION_MODES:
        return False
    return norm(mode) == norm(cfg_mode) or (norm(mode) == "manual" and cfg_mode != "plan")


def is_resume(spec):
    return "resume" in spec


def validate_spec(spec, spec_path, rules):
    if not ID_RE.fullmatch(spec["id"]) or os.path.basename(spec_path) != spec["id"] + ".json":
        raise Refused("id")
    if "replace_stuck" in spec and spec["replace_stuck"] != "true":
        raise Refused("replace_stuck")
    if not NAME_RE.fullmatch(spec["name"]):
        raise Refused("name")
    if is_resume(spec):
        if not UUID_RE.fullmatch(spec["resume"]):
            raise Refused("resume id")
        if spec["resume_mode"] not in RESUME_MODES:
            raise Refused("resume_mode")
        if (not os.path.isabs(spec["account_dir"]) or BAD_FOLDER_CHARS.search(spec["account_dir"])
                or os.path.normcase(os.path.normpath(spec["account_dir"])) != os.path.normcase(os.path.normpath(rules["account_dir"]))):
            raise Refused("account_dir")
    else:
        if spec["model"] not in rules["models"]:
            raise Refused("model")
        if spec["effort"] not in rules["efforts"]:
            raise Refused("effort")
        if spec["permission_mode"] not in PERMISSION_MODES:
            raise Refused("permission_mode")
        if not mode_allowed(spec["permission_mode"], rules.get("permission_mode")):          # the config is the ceiling (start.parse has the same rule)
            raise Refused("permission_mode")
    exe = spec["claude_exe"]
    if (not os.path.isabs(exe) or not exe.replace("/", "\\").lower().endswith("\\claude.exe") or BAD_FOLDER_CHARS.search(exe)
            or not os.path.isfile(exe)
            or os.path.normcase(os.path.normpath(exe)) != os.path.normcase(os.path.normpath(rules["claude_exe"]))):
        raise Refused("claude_exe")
    pf = spec["prompt_file"]
    if os.path.normcase(os.path.abspath(pf)) != os.path.normcase(os.path.join(os.path.dirname(spec_path), spec["id"] + ".prompt.txt")):
        raise Refused("prompt_file")
    return check_folder(spec["folder"], rules)


BYPASS_TEXT = "a settings file asks for bypassPermissions"
SETTINGS_UNCHECKED_TEXT = "a settings file could not be checked for bypassPermissions"
OPEN_TEXT = "the session is open"
UNKNOWN_TEXT = "the bridge could not tell whether the session is open"


def settings_refusal(account_dir, folder):
    """None, or a fixed sentence (BYPASS_TEXT, SETTINGS_UNCHECKED_TEXT) when a resume must be refused because of the settings files. ONLY `permissions.defaultMode` is read, from <account dir>/settings.json, <folder>/.claude/settings.json and
    <folder>/.claude/settings.local.json. A missing file is fine; a file that cannot be read or does not parse as a JSON object refuses
    (fail closed). Nothing of a file's content is returned, printed or logged."""
    paths = [os.path.join(account_dir, "settings.json"), os.path.join(folder, ".claude", "settings.json"),
             os.path.join(folder, ".claude", "settings.local.json")]
    for p in paths:
        try:
            with open(p, "rb") as f:
                raw = f.read(MAX_SETTINGS + 1)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError:
            return SETTINGS_UNCHECKED_TEXT
        if len(raw) > MAX_SETTINGS:
            return SETTINGS_UNCHECKED_TEXT
        try:
            d = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            return SETTINGS_UNCHECKED_TEXT
        if not isinstance(d, dict):
            return SETTINGS_UNCHECKED_TEXT
        perm = d.get("permissions")
        if isinstance(perm, dict) and "defaultMode" in perm:
            v = perm["defaultMode"]
            if not isinstance(v, str) or v.strip().lower() == "bypasspermissions":
                return BYPASS_TEXT
    return None


def pid_alive(pid):
    """True when a process with this pid exists (Windows: OpenProcess + GetExitCodeProcess; elsewhere os.kill(pid, 0))."""
    if not isinstance(pid, int) or isinstance(pid, bool) or not 1 <= pid <= PID_MAX:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            return ctypes.get_last_error() == 5
        try:
            code = wintypes.DWORD()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def session_liveness(account_dir, sid, alive=None):
    """"live", "closed" or "unknown" for a session id in <account dir>/sessions (the same rules as bridge.status._account_liveness: a folder
    that cannot be listed, a pid file that cannot be read, is not a regular file or is oversized is unknown unless its raw bytes name the
    session (live); a file that does not parse is live when its raw bytes name the session, else ignored)."""
    alive = alive or pid_alive
    want = str(sid).lower()
    sdir = os.path.join(account_dir, "sessions")
    try:
        entries = sorted(os.scandir(sdir), key=lambda e: e.name)
    except FileNotFoundError:
        return "closed"
    except OSError:
        return "unknown"
    unknown = False
    for e in entries:
        if not SESSION_FILE_RE.fullmatch(e.name):
            continue
        try:
            try:
                st = os.lstat(e.path)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                unknown = True
                continue
            with open(e.path, "rb") as f:
                raw = f.read(MAX_SESSION_JSON + 1)
        except OSError:
            unknown = True
            continue
        mentions = want.encode("utf-8", "replace") in raw.lower()
        if len(raw) > MAX_SESSION_JSON:
            if mentions:
                return "live"
            unknown = True
            continue
        try:
            d = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            d = None
        ok = isinstance(d, dict)
        pid, fsid, cwd = (d.get("pid"), d.get("sessionId"), d.get("cwd")) if ok else (None, None, None)
        if not (ok and isinstance(pid, int) and not isinstance(pid, bool) and 1 <= pid <= PID_MAX and isinstance(fsid, str)
                and UUID_RE.fullmatch(fsid) and isinstance(cwd, str)):
            if mentions:
                return "live"
            continue
        if fsid.lower() == want and alive(pid):
            return "live"
    return "unknown" if unknown else "closed"


FOLDER_BUSY_TEXT = "a session is already running in that folder"
FOLDER_UNKNOWN_TEXT = "the bridge could not tell whether a session is already running in that folder"


def _norm_dir(p):
    return os.path.normcase(os.path.realpath(str(p))).rstrip("\\/")


def folder_liveness(account_dirs, folder, alive=None):
    """"live", "closed" or "unknown": is a session running in `folder` (real path, case-insensitive) in ANY of the account folders? The same
    parse rules as session_liveness above (and as bridge.status.folder_liveness): a sessions folder that cannot be listed, a pid file that is not
    a regular file, cannot be read or is oversized is unknown unless its raw bytes name the folder (then live); a file that does not parse is
    live when its raw bytes name the folder, else ignored; a good file with a live pid and the same real cwd is live. Live wins over unknown."""
    alive = alive or pid_alive
    want = _norm_dir(folder)
    needles = {want.lower(), want.lower().replace("\\", "\\\\"), want.lower().replace("\\", "/")}
    result = "closed"
    for adir in account_dirs:
        try:
            entries = sorted(os.scandir(os.path.join(adir, "sessions")), key=lambda e: e.name)
        except FileNotFoundError:
            continue
        except OSError:
            result = "unknown"
            continue
        for e in entries:
            if not SESSION_FILE_RE.fullmatch(e.name):
                continue
            try:
                try:
                    st = os.lstat(e.path)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                    result = "unknown"
                    continue
                with open(e.path, "rb") as f:
                    raw = f.read(MAX_SESSION_JSON + 1)
            except OSError:
                result = "unknown"
                continue
            low = raw.decode("utf-8", "replace").lower()
            mentions = any(n and (n in low or n in low.replace("\\\\", "\\")) for n in needles)
            if len(raw) > MAX_SESSION_JSON:
                if mentions:
                    return "live"
                result = "unknown"
                continue
            try:
                d = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                d = None
            ok = isinstance(d, dict)
            pid, cwd = (d.get("pid"), d.get("cwd")) if ok else (None, None)
            if not (ok and isinstance(pid, int) and not isinstance(pid, bool) and 1 <= pid <= PID_MAX and isinstance(cwd, str)):
                if mentions:
                    return "live"
                continue
            if _norm_dir(cwd) == want and alive(pid):
                return "live"
    return result


class Blocked(Refused):
    """A resume that is valid but must not start now (the session is open or cannot be checked, or a settings file asks for bypass)."""


OTHER_RUNNING_TEXT = "another session is already running in that folder"
OTHER_UNKNOWN_TEXT = "the bridge could not tell whether another session is running in that folder"
OPENING_TEXT = "a session is being opened in that folder"
OPENING_S = 180.0
OPENING_PREFIX = "bridge-opening-"


def resume_guards(spec, folder, rules, alive=None):
    """Right before claude starts: Blocked unless the session is closed in the main account and no settings file asks
    for bypassPermissions, and no OTHER session is running in the folder (any configured account; the target is closed, so a
    live session there is another one), or that cannot be told."""
    why = settings_refusal(rules["account_dir"], folder)
    if why:
        raise Blocked(why)
    live = session_liveness(rules["account_dir"], spec["resume"], alive)
    if live == "live":
        raise Blocked(OPEN_TEXT)
    if live != "closed":
        raise Blocked(UNKNOWN_TEXT)
    other = folder_liveness(rules.get("account_dirs") or [rules["account_dir"]], folder, alive)
    if other == "live":
        raise Blocked(OTHER_RUNNING_TEXT)
    if other != "closed":
        raise Blocked(OTHER_UNKNOWN_TEXT)


def opening_lock(folder, repo=None, clock=None):
    """Right before claude starts for a START or RESUME spec, take the per-folder lock logs/bridge-opening-<sha1 of the normcased
    real folder, 16 hex>.lock with O_EXCL. Blocked when one younger than 180 s exists (abs(): a clock set back does not end the window early);
    an older one is replaced. The lock is left in place (it expires by its age). Blocked, too, when the lock cannot be taken."""
    import hashlib
    import time
    now = (clock or time.time)()
    logs = os.path.join(repo or REPO, "logs")
    key = hashlib.sha1(os.path.normcase(os.path.realpath(str(folder))).encode("utf-8", "replace")).hexdigest()[:16]
    path = os.path.join(logs, f"{OPENING_PREFIX}{key}.lock")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for attempt in (0, 1):
        try:
            fd = os.open(path, flags)
        except FileExistsError:
            if attempt:
                raise Blocked(OPENING_TEXT)
            try:
                st = os.lstat(path)
            except OSError:
                raise Blocked(OPENING_TEXT)
            if not stat.S_ISREG(st.st_mode) or abs(now - st.st_mtime) < OPENING_S:
                raise Blocked(OPENING_TEXT)
            try:
                os.unlink(path)                              # a stale lock is replaced
            except OSError:
                raise Blocked(OPENING_TEXT)
            continue
        except OSError:
            raise Blocked("the opening lock could not be taken")
        try:
            os.write(fd, repr(now).encode("ascii"))
        except OSError:
            pass
        finally:
            os.close(fd)
        return path
    raise Blocked(OPENING_TEXT)


def start_guards(spec, folder, rules, alive=None):
    """Right before claude starts a NEW session (one session per folder): Blocked when a session is already running in the folder (any
    configured account), or when that cannot be told. Repeats the bridge's own check, which ran before the start slot was taken."""
    live = folder_liveness(rules.get("account_dirs") or [rules["account_dir"]], folder, alive)
    if live == "live" and spec.get("replace_stuck") == "true":
        return                                           # the bridge checked seconds ago that no session in this folder is working
    if live == "live":
        raise Blocked(FOLDER_BUSY_TEXT)
    if live != "closed":
        raise Blocked(FOLDER_UNKNOWN_TEXT)


def read_prompt(path):
    try:
        import stat as _stat
        st = os.lstat(path)
        if not _stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_size > PROMPT_MAX_BYTES:
            raise Refused("prompt file")
        with open(path, "rb") as f:
            text = f.read(PROMPT_MAX_BYTES + 1).decode("utf-8", "replace")
    except OSError:
        raise Refused("prompt unreadable")
    text = text.replace("\x00", "")[:PROMPT_CAP]
    if not text.startswith(WRAPPER_PREFIXES):
        raise Refused("prompt wrapper")
    return text


def clean_env(base=None):
    env = {}
    for k, v in (os.environ if base is None else base).items():
        u = k.upper()
        if u.startswith(DROP_PREFIXES) or u in DROP_NAMES:
            continue
        env[k] = v
    env["ARCHIE_BRAIN_PORT"] = "18766"
    return env


def build_argv(spec, prompt):
    if is_resume(spec):
        # "restore": exactly [claude, --resume, <uuid>, <prompt>] (the session keeps its own saved permission mode and its project's rules);
        # "manual": [claude, --resume, <uuid>, --permission-mode, manual, <prompt>]. Never --model, --effort, --remote-control, --name or any
        # --dangerously-* flag, and never another mode.
        mode = spec.get("resume_mode", "restore")
        if mode not in RESUME_MODES:
            raise Refused("resume_mode")
        argv = [spec["claude_exe"], "--resume", spec["resume"].lower()] + (["--permission-mode", "manual"] if mode == "manual" else []) + [prompt]
        if not UUID_RE.fullmatch(argv[2]) or not prompt.startswith(WRAPPER_PREFIXES) or prompt.startswith("-"):
            raise Refused("resume argv")
        return argv
    mode = "manual" if spec["permission_mode"] == "default" else spec["permission_mode"]        # "default" is only an alias of "manual"
    return [spec["claude_exe"], "--model", spec["model"], "--effort", spec["effort"], "--permission-mode", mode,
            "--name", spec["name"], "--remote-control", spec["name"], prompt]


def main(argv=None, *, repo=None, config_path=None, run=None, wait=input, out=print, env=None, alive=None, clock=None):
    """0 = claude ran (its own exit code is shown), 2 = the spec was refused (nothing was run). `alive` (tests) replaces the pid check, `clock`
    the time source of the opening lock."""
    argv = sys.argv[1:] if argv is None else argv
    run = run or (lambda a, e, cwd: subprocess.call(a, env=e, cwd=cwd, shell=False))
    try:
        if len(argv) != 1:
            raise Refused("usage")
        rules = load_rules(config_path)
        spec, spec_path = read_spec(argv[0], repo)
        folder = validate_spec(spec, spec_path, rules)
        prompt = read_prompt(spec["prompt_file"])
        cmd = build_argv(spec, prompt)
        if is_resume(spec):
            resume_guards(spec, folder, rules, alive)       # the last thing before claude starts
        else:
            start_guards(spec, folder, rules, alive)        # one session per folder: the same, for a new session
        opening_lock(folder, repo, clock)                   # one opening per folder per 180 s (start and resume): taken right before claude
    except Blocked as e:
        out(f"Archie Bridge launcher: not started ({e}). Nothing was started.")
        _pause(wait)
        return 2
    except Refused as e:
        out(f"Archie Bridge launcher: spec refused ({e}). Nothing was started.")
        _pause(wait)
        return 2
    code = None
    try:
        code = run(cmd, clean_env(env), folder)
    except Exception as e:
        out(f"Archie Bridge launcher: could not run claude ({type(e).__name__}).")
    else:
        out(f"Archie Bridge launcher: claude exited with code {code}.")
    _pause(wait)
    return 0


def _pause(wait):
    try:
        wait("Press Enter to close this tab. ")
    except (EOFError, KeyboardInterrupt, OSError):
        pass


if __name__ == "__main__":
    sys.exit(main())
