"""Small helpers for task files: parsing, path checks, ids, time stamps and the redactor of personal strings."""
import hashlib
import os
import re
import time
from pathlib import Path


class TaskError(Exception):
    """A task file that cannot be run. `meta` is whatever frontmatter was read before the problem (its id may name the result)."""

    def __init__(self, reason, meta=None):
        super().__init__(reason)
        self.reason, self.meta = reason, meta or {}


class PathProblem(Exception):
    pass
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")
_ACCOUNT_KEY = re.compile(r"e-?mail|organi[sz]ation|\borg\b|org[_-]?(?:id|uuid|name)|account|user[_-]?id|userid", re.I)
_ACCOUNT_SUBKEY = {"id", "uuid", "name", "email", "address", "display_name", "displayname", "emailaddress"}
_NOT_A_VALUE = {"none", "null", "true", "false", "unknown", "n/a", "undefined"}


def _env_get(env, name):
    for k, v in env.items():
        if str(k).upper() == name:
            return str(v)
    return ""


class Redactor:
    """`redact(text) -> (text, count)`. The user profile path (either slash style, any case) becomes `<home>`, e-mail-shaped text `<email>`,
    values learned from account fields `<account>`, the bare user name `<user>`. `environ` defaults to the real environment."""
    MAX_LEARNED = 40

    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        self.learned = set()
        self.home_re = self.user_re = None
        profile = _env_get(env, "USERPROFILE").strip()
        parts = [p for p in re.split(r"[\\/]+", profile) if p] if profile else []
        if len(parts) >= 2:
            self.home_re = re.compile(r"[\\/]+".join(re.escape(p) for p in parts) + r"(?![A-Za-z0-9_])", re.I)
        user = _env_get(env, "USERNAME").strip()
        if len(user) >= 3:
            self.user_re = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(user) + r"(?![A-Za-z0-9_])", re.I)

    def learn(self, obj, _depth=0, _under=False):
        """Collect account-field values (strings under keys such as email, organization, account...) from a CLI event or result dict."""
        if _depth > 8 or len(self.learned) >= self.MAX_LEARNED:
            return
        if isinstance(obj, dict):
            for k, v in obj.items():
                ks = str(k)
                hit = bool(_ACCOUNT_KEY.search(ks))
                if isinstance(v, str):
                    if hit or (_under and ks.lower() in _ACCOUNT_SUBKEY):
                        self._add(v)
                elif isinstance(v, (dict, list)):
                    self.learn(v, _depth + 1, hit or (_under and ks.lower() in _ACCOUNT_SUBKEY))
        elif isinstance(obj, list):
            for x in obj[:50]:
                if isinstance(x, str):
                    if _under:
                        self._add(x)
                else:
                    self.learn(x, _depth + 1, _under)

    def _add(self, v):
        v = v.strip()
        if 3 <= len(v) <= 200 and v.lower() not in _NOT_A_VALUE and "\n" not in v:
            self.learned.add(v)

    def redact(self, text):
        t, total = str(text), 0
        if self.home_re is not None:
            t, n = self.home_re.subn("<home>", t)
            total += n
        t, n = EMAIL_RE.subn("<email>", t)
        total += n
        for v in sorted(self.learned, key=len, reverse=True):
            t, n = re.subn(re.escape(v), "<account>", t, flags=re.I)
            total += n
        if self.user_re is not None:
            t, n = self.user_re.subn("<user>", t)
            total += n
        return t, total


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


def hash_id(prefix, name):
    """An id for a file whose own id is unusable or already taken: a hash of the file name (safe in a file name)."""
    return prefix + "-" + hashlib.sha1(str(name).encode("utf-8", "replace")).hexdigest()[:12]


def _real(p):
    return os.path.realpath(str(p))


def inside(child, parent):
    """True when the REAL path of `child` is `parent` or below it (symlinks and junctions resolved; case-insensitive on Windows)."""
    try:
        c, p = os.path.normcase(_real(child)), os.path.normcase(_real(parent))
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def has_private(path):
    """True when any part of the path is a folder called Private (any case). A hint only: an 8.3 short name such as PRIVAT~1 is not
    recognised; the real protection for Private is the reading session's own guard, not this module."""
    return any(part.lower() == "private" for part in Path(str(path)).parts)
_KEY_LINE = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:[ \t]*(.*)")


def _value(raw):
    v = raw.strip()
    if v[:1] in ("'", '"'):
        end = v.find(v[0], 1)
        if end > 0:
            return v[1:end]
        return v[1:]
    return re.sub(r"\s+#.*$", "", v).strip()


def parse_task_text(text):
    """Split a task file into (frontmatter dict, body). A deliberately small YAML subset: `key: value` lines (optionally quoted, with a
    trailing `# comment`), blank lines, comment lines, and indented or `- ` list lines (ignored). Anything else is a TaskError."""
    text = str(text).lstrip("\ufeff")
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise TaskError("no frontmatter: the file must start with a line containing only ---")
    meta, end = {}, None
    for i in range(1, len(lines)):
        ln = lines[i]
        if ln.strip() == "---":
            end = i
            break
        if not ln.strip() or ln.lstrip().startswith("#") or ln[:1] in (" ", "\t") or ln.startswith("- "):
            continue
        m = _KEY_LINE.fullmatch(ln.rstrip())
        if not m:
            raise TaskError(f"frontmatter line {i + 1} is not `key: value`", meta)
        key, val = m.group(1).lower(), _value(m.group(2))
        if len(val) > 500:
            raise TaskError(f"frontmatter value for {key} is too long", meta)
        if key in meta:
            raise TaskError(f"frontmatter key {key} appears twice", meta)
        meta[key] = val
    if end is None:
        raise TaskError("frontmatter is not closed with a second --- line", meta)
    return meta, "\n".join(lines[end + 1:]).strip()
_LOOKALIKE = re.compile(r"<(\s*/?\s*(?:owner|gateway-note)\b)", re.I)


def tame(text):
    """Escape lookalikes of the gateway's own wrappers (`<owner ...>` is how the owner's real turns arrive, `<gateway-note>` how its notes do),
    in any case, so text from a file cannot pass as either. (`<untrusted` lookalikes are escaped by untrusted.wrap.)"""
    return _LOOKALIKE.sub(lambda m: "&lt;" + m.group(1), str(text))
