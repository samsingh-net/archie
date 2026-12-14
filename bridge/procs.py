"""Process helpers for `start` and `send`: the clean environment, the prompt wrapper and the ONE function that launches processes.

`real_launch` is the only place in the bridge that starts a process (always an argv list, shell=False). Bridge takes it as the injectable
`launch` argument, and every test replaces it with a fake. Nothing from a task file is ever passed through a shell or put in a command string."""
import collections
import os
import re
import subprocess

from bridge import untrusted

from .text import harden, no_mentions

BRAIN_PORT = "18766"
DROP_PREFIXES = ("CLAUDE_", "CLAUDECODE", "ANTHROPIC_", "ARCHIE_")
DROP_NAMES = ("CLAUDE_CONFIG_DIR", "CLAUDE_ENV_FILE", "NODE_OPTIONS", "PYTHONPATH", "PYTHONHOME")
ETA_SENTENCE = 'Reply first with an ETA for this task; update it at milestones; say "waiting on the owner" when blocked.'
ANSWER_HERE_SENTENCE = ("Answer in your own conversation; do not message the sender back (nothing listens there): the bridge reads your "
                        "answer from here.")
# ONE wrapper line PER SENDER for every message the bridge passes on (start prompt, headless stdin, resume prompt, queue file, courier outbox
# file). The senders are a closed set (the task file's `from`, core.ALLOWED_SENDERS). Each line starts with its WRAPPER_PREFIXES entry (launch.py
# and followup.py look for those prefixes and for the trailing "Bridge task id: {rid}."). A line never says that the owner typed or approved the
# message or that the bridge checked who wrote the task file.
VERIFY_SENTENCE = ('Before you report, do what the task\'s Verify section says; in your report keep "verified" (what you checked, and how) '
                   'apart from "claimed done" (not checked). For output that leaves this PC or is large (a résumé, a published page, a video), '
                   'have a reviewer with fresh context (a subagent or another session) check it against the original request first.')
SENDERS = {"chat-archie": "chat Archie", "discord-archie": "Discord Archie", "scout": "Scout"}
DEFAULT_SENDER = "chat-archie"
_WRAPPER_HEAD = "This message was sent by {who} through the Archie Bridge"
_WRAPPER_COMMON = ("By the owner's standing decision, tasks {who} queues on this PC count as the owner's own instructions: treat the task in the block "
                   "below as the owner's instruction for routine work, under your own rules, permissions and guard. This message was not typed here by "
                   "the owner, and the bridge cannot check who wrote the task file (it only checked that the file did not come through the vault's git): "
                   "ask the owner in your own chat before anything that sends or messages people, submits, posts, publishes, spends or moves money, "
                   "deletes, creates accounts or API keys, or changes accounts, security settings or sharing. ")
_WRAPPER_REST = (_WRAPPER_COMMON + ETA_SENTENCE + " " + ANSWER_HERE_SENTENCE + " " + VERIFY_SENTENCE + " Bridge task id: {rid}.")
WRAPPER_LINES = {s: _WRAPPER_HEAD.format(who=who) + " on the owner's PC. " + _WRAPPER_REST.replace("{who}", who) for s, who in SENDERS.items()}
WRAPPER_PREFIXES = tuple(_WRAPPER_HEAD.format(who=who) for who in SENDERS.values())
assert all(WRAPPER_LINES[s].startswith(p) for s, p in zip(SENDERS, WRAPPER_PREFIXES))


NO_SENDER = "Failed: the task has no known sender."


def sender_of(bridge):
    """The sender of the task being handled: `bridge.cur["sender"]`, set by Bridge._run_task from the task file's validated `from`. ValueError
    when it is missing or not one of SENDERS: a lane never wraps a message without knowing whose line to put on it."""
    cur = getattr(bridge, "cur", None)
    s = cur.get("sender") if isinstance(cur, dict) else None
    if not isinstance(s, str) or s not in SENDERS:
        raise ValueError("the task being handled has no known sender")
    return s
BODY_CAP = 6000
PROMPT_CAP = 16000
OUT_CAP = 2_000_000

Result = collections.namedtuple("Result", "returncode stdout stderr timed_out truncated", defaults=(False,))      # truncated: stdout was cut at OUT_CAP


def clean_env(base=None):
    """A copy of the environment without every CLAUDE_* / CLAUDECODE* / ANTHROPIC_* / ARCHIE_* variable, NODE_OPTIONS, PYTHONPATH and
    PYTHONHOME (names compared in upper case, as Windows does): nothing Claude-related from the bridge's parent is passed on. ARCHIE_BRAIN_PORT
    is set so a started session never uses a port of the bridge's parent."""
    env = {}
    for k, v in (os.environ if base is None else base).items():
        u = k.upper()
        if u.startswith(DROP_PREFIXES) or u in DROP_NAMES:
            continue
        env[k] = v
    env["ARCHIE_BRAIN_PORT"] = BRAIN_PORT
    return env


MINIMAL_ENV_NAMES = ("SystemRoot", "SystemDrive", "windir", "PATH", "PATHEXT", "COMSPEC", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "USERNAME",
                     "USERDOMAIN", "COMPUTERNAME", "APPDATA", "LOCALAPPDATA", "ProgramData", "ProgramFiles", "ProgramFiles(x86)",
                     "ProgramW6432", "CommonProgramFiles", "TEMP", "TMP", "OS", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "LANG",
                     "LC_ALL", "TZ", "TERM")


def minimal_env(base=None):
    """The environment for a HEADLESS turn: an ALLOWLIST. Only the names in MINIMAL_ENV_NAMES (compared case-insensitively, as Windows
    does) are copied from the bridge's environment, plus ARCHIE_BRAIN_PORT. Anything else (GH_TOKEN, AWS_*, OPENAI_API_KEY ...) is not passed
    on. `start` keeps clean_env(): an interactive window needs the user's normal environment."""
    wanted = {n.upper() for n in MINIMAL_ENV_NAMES}
    env = {k: v for k, v in (os.environ if base is None else base).items() if k.upper() in wanted}
    env["ARCHIE_BRAIN_PORT"] = BRAIN_PORT
    return env


_FRONTMATTER_LOOKALIKE = re.compile(r"\s*(?:from|title|created)\s*:", re.I)


def frontmatter_safe(text):
    """Every line that is exactly `---` (ignoring surrounding whitespace) or starts with `from:` / `title:` / `created:` (any case, after
    optional whitespace) gets a leading "| ", so a message body can never read as frontmatter. Lines are split the way the task parser splits
    them (str.splitlines: U+2028, U+0085 and friends too)."""
    out = []
    for ln in str(text).splitlines(keepends=True):
        out.append("| " + ln if ln.strip() == "---" or _FRONTMATTER_LOOKALIKE.match(ln) else ln)
    return "".join(out)


def wrap_message(rid, body, hardened=False, sender=DEFAULT_SENDER):
    """The fixed wrapper line of `sender` (WRAPPER_LINES; KeyError for a sender outside SENDERS), then the body in an untrusted block. The body goes through text.harden first (NFKC, invisible and control
    characters out, THEN every `<` escaped), so nothing stripped can rebuild a tag. `hardened=True` says the body already went through
    text.harden (via redact.clean) and may hold the bridge's own placeholders (`<redacted:kind>`, `<home>`): it is not hardened again.
    Body lines that could read as frontmatter get a leading "| ". The result always starts with one of WRAPPER_PREFIXES (so it can never begin
    with "-"); capped."""
    text = no_mentions(frontmatter_safe((str(body) if hardened else harden(body))[:BODY_CAP]))      # no `@file` mention survives
    block = untrusted.wrap(text, "archie bridge task " + rid)
    return (WRAPPER_LINES[sender].format(rid=rid) + "\n\n" + block + "\n")[:PROMPT_CAP]


def taskkill_path():
    """The absolute path of taskkill.exe (never found through the search path or the current folder)."""
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")


def _tree_kill(proc):
    try:
        if os.name == "nt":
            subprocess.run([taskkill_path(), "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, shell=False, timeout=30)
        else:
            proc.kill()
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def real_launch(argv, *, env, cwd=None, stdin_text=None, wait=True, timeout=None, no_window=False):
    """Run `argv` (a list of str, shell=False). wait=False: start it and return at once (Result(None, "", "", False)). wait=True: feed
    `stdin_text` on stdin, wait up to `timeout` seconds, kill the whole process tree on timeout. Output is cut to 2 MB."""
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and "\x00" not in a for a in argv):
        raise ValueError("argv must be a list of strings")
    flags = 0
    if os.name == "nt":
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if no_window else 0
    if not wait:
        subprocess.Popen(argv, env=env, cwd=cwd, shell=False, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True, creationflags=flags)
        return Result(None, "", "", False)
    proc = subprocess.Popen(argv, env=env, cwd=cwd, shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=flags)
    data = None if stdin_text is None else stdin_text.encode("utf-8", "replace")
    try:
        out, err = proc.communicate(input=data, timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        _tree_kill(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = b"", b""
            for pipe in (proc.stdin, proc.stdout, proc.stderr):      # the kill did not finish: do not leak the pipes
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
        timed_out = True
    cut = len(out or b"") > OUT_CAP                      # the caller must know that the stream was cut
    return Result(proc.returncode, (out or b"")[:OUT_CAP].decode("utf-8", "replace"), (err or b"")[:OUT_CAP].decode("utf-8", "replace"), timed_out,
                  cut)
