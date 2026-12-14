"""Notify hook for Claude Code (Stop and Notification events). Optional: nothing runs it until the owner adds it to a settings file.

    python notify_hook.py <results-folder> --allow <folder> [--allow <folder> ...]     (the hook JSON arrives on stdin)

For a Stop or Notification event it appends ONE line to `<results-folder>/notify-YYYY-MM-DD.md`:

    HH:MM:SS | session name | status | session text: summary

- Folder rules: a line is written only when the session's `cwd` is inside one of the `--allow` folders (no `--allow` = nothing is written),
  and never when the `cwd` has a `Private` part or is on drive `V:` (any letter case), even inside an allowed folder.
- status: `done` (Stop) or `needs-owner` (Notification). A usage-limit notification (`notification_type` `quota_auto_resume_fired`, `_stale`
  or `_disabled`) is `resumed` or `needs-owner` with a FIXED sentence after `hook: ` (the payload's message is not written).
- summary (text written by a model, so the cell starts with `session text: `): `<` becomes `&lt;`, the home folder becomes `<home>`, e-mail
  addresses become `<email>`, anything shaped like a secret becomes `<redacted>`, control characters are removed, cut to 120 characters.
- Standard library only. It never raises and always exits 0, so it can never block or fail a session.
- It writes nothing else, sends nothing, opens no network connection. A phone push is NOT part of this file.
"""
import datetime
import json
import os
import re
import sys

SUMMARY_CHARS = 120
NAME_CHARS = 40
EVENTS = {"Stop": "done", "Notification": "needs-owner"}
# Usage-limit notifications (Claude Code v2.1.234 or later, setting autoContinueAtUsageLimit): notification_type -> (status, fixed text). The
# text is the hook's own (so the cell starts with `hook: `, not `session text: `); nothing from the payload's message is written for these.
QUOTA = {
    "quota_auto_resume_fired": ("resumed", "the usage limit reset and the session continued by itself"),
    "quota_auto_resume_stale": ("needs-owner", "the usage limit reset, but the PC was asleep too long: press Enter in the session to continue"),
    "quota_auto_resume_disabled": ("needs-owner", "the usage limit reset, but automatic continue is switched off: continue the session by hand"),
}
READ_BYTES = 200_000                         # how much of the end of a transcript is read to find the last assistant text

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f  ​-‏‪-‮⁠﻿]")
_SECRETS = [re.compile(p, re.I) for p in (
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
    r"\bsk-[A-Za-z0-9_\-]{8,}",                                   # Anthropic / OpenAI style keys
    r"\bgh[pousr]_[A-Za-z0-9]{8,}",                               # GitHub tokens
    r"\bgithub_pat_[A-Za-z0-9_]{8,}",
    r"\b(?:AKIA|ASIA)[A-Z0-9]{12,}",                              # AWS key ids
    r"\bAIza[0-9A-Za-z_\-]{10,}",                                 # Google keys
    r"\bxox[abprs]-[A-Za-z0-9\-]{8,}",                            # Slack tokens
    r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{8,}",              # Stripe keys
    r"\beyJ[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]{6,}\.[A-Za-z0-9_\-]*",   # JWTs
    r"\bBearer\s+[A-Za-z0-9._~+/\-]{8,}=*",
    r"\b[a-z][a-z0-9+.\-]*://[^\s/:@]+:[^\s/@]+@",                # user:password@ in a URL
    r"(?:\b[\w.\-]*(?:password|passwd|pwd|secret|token|api[_\-]?key|auth|credential)[\w.\-]*\s*[:=]\s*)\S{4,}",
    r"\b[0-9a-f]{32,}\b",                                         # long hex strings (hashes, keys)
    r"(?<![A-Za-z0-9/+_\-])(?=[A-Za-z0-9/+_\-]{32,})(?=[A-Za-z0-9/+_\-]*\d)(?=[A-Za-z0-9/+_\-]*[A-Za-z])[A-Za-z0-9/+_\-]{32,}(?![A-Za-z0-9/+_\-])",
)]


def _home_rx():
    """A pattern for the user's home folder (from expanduser), either slash style, any letter case; None when it cannot be told."""
    home = os.path.expanduser("~")
    parts = [p for p in re.split(r"[\\/]+", home) if p] if home and home != "~" else []
    if len(parts) < 2:
        return None
    sep = r"[\\/]+"
    return re.compile(sep.join(re.escape(p) for p in parts), re.I)


_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+")


def mask(text):
    """`<` escaped as `&lt;`, the home folder as `<home>`, e-mail addresses as `<email>`."""
    t = scrub(str(text).replace("<", "&lt;"))                 # secrets first: `user:pass@host` must not be taken for an e-mail address
    rx = _home_rx()
    if rx:
        t = rx.sub("<home>", t)
    return _EMAIL.sub("<email>", t)


def _norm_dir(p):
    return os.path.normcase(os.path.normpath(str(p).replace("/", "\\"))).rstrip("\\") + "\\"


def inside_allowed(cwd, allow):
    """True when `cwd` is inside one of the `allow` folders, has no `Private` part and is not on drive V: (any letter case)."""
    if not isinstance(cwd, str) or not cwd.strip() or not allow:
        return False
    raw = cwd.replace("/", "\\")
    if re.match(r"\s*v:", raw, re.I) or any(p.strip(" .").lower() == "private" for p in raw.split("\\")):
        return False
    c = _norm_dir(cwd)
    return any(c.startswith(_norm_dir(a)) for a in allow if isinstance(a, str) and a.strip())


def scrub(text):
    """`text` with every secret-shaped part replaced by `<redacted>`."""
    out = str(text)
    for rx in _SECRETS:
        out = rx.sub("<redacted>", out)
    return out


def one_line(text, limit):
    """Control characters removed, line breaks and runs of blanks turned into single spaces, then cut to `limit` characters."""
    t = str(text).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    t = _CONTROL.sub("", t)
    return " ".join(t.split())[:limit]


def summary_text(text):
    """The summary of a line: secrets replaced FIRST (on the whole text, so a secret cut by the limit cannot leak a half), then cleaned and cut."""
    t = one_line(scrub(mask(one_line(text, 4 * SUMMARY_CHARS + 2000))), SUMMARY_CHARS)
    return "session text: " + t.replace("|", "/")


def session_name(payload):
    """The session's name when the payload has one, else the last part of its folder, else `session`."""
    for key in ("session_name", "name"):
        v = payload.get(key)
        if isinstance(v, str) and v.strip():
            return one_line(scrub(mask(v)), NAME_CHARS).replace("|", "/") or "session"
    cwd = payload.get("cwd")
    if isinstance(cwd, str):
        parts = [p for p in re.split(r"[\\/]+", cwd) if p]
        if parts:
            return one_line(scrub(mask(parts[-1])), NAME_CHARS).replace("|", "/") or "session"
    return "session"


def last_assistant_text(path):
    """The last assistant text in the tail of a transcript file (JSON lines), or ''. Reads at most READ_BYTES from the end."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - READ_BYTES))
            data = f.read().decode("utf-8", "replace")
    except (OSError, TypeError, ValueError):
        return ""
    found = ""
    for ln in data.splitlines():
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("type") != "assistant" or row.get("isSidechain"):
            continue
        msg = row.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, str):
            found = content
        elif isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text" and isinstance(c.get("text"), str)]
            if any(t.strip() for t in texts):
                found = "\n".join(texts)
    lines = [ln for ln in found.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def event_summary(payload):
    """The raw summary text for an event: a Notification's `message`; a Stop's `last_assistant_message`, else the last line of the assistant's
    last text in the transcript."""
    event = payload.get("hook_event_name")
    if event == "Notification":
        m = payload.get("message")
        return m if isinstance(m, str) else ""
    m = payload.get("last_assistant_message")
    if isinstance(m, str) and m.strip():
        lines = [ln for ln in m.splitlines() if ln.strip()]
        return lines[-1] if lines else ""
    return last_assistant_text(payload.get("transcript_path"))


def build_line(payload, now, allow=()):
    """`time | session name | status | summary`, or None for any event other than Stop and Notification."""
    status = EVENTS.get(payload.get("hook_event_name")) if isinstance(payload, dict) else None
    if status is None or not inside_allowed(payload.get("cwd"), allow):
        return None
    kind = payload.get("notification_type")
    if status == "needs-owner" and isinstance(kind, str) and kind in QUOTA:
        status, fixed = QUOTA[kind]
        return f"{now.strftime('%H:%M:%S')} | {session_name(payload)} | {status} | hook: {fixed}"
    return f"{now.strftime('%H:%M:%S')} | {session_name(payload)} | {status} | {summary_text(event_summary(payload))}"


def append_line(folder, line, now):
    """Append `line` to `<folder>/notify-YYYY-MM-DD.md` (the folder is created when missing). A symlink at that path is refused."""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"notify-{now.strftime('%Y-%m-%d')}.md")
    if os.path.islink(path):
        return None
    with open(path, "a", encoding="utf-8", errors="replace", newline="\n") as f:
        f.write(line + "\n")
    return path


def main(argv=None, stdin=None, now=None):
    """Read the hook JSON, append one line. Always returns 0."""
    try:
        argv = list(sys.argv[1:] if argv is None else argv)
        if not argv:
            return 0
        folder, allow, i = argv[0], [], 1
        while i < len(argv):
            if argv[i] == "--allow" and i + 1 < len(argv):
                allow.append(argv[i + 1])
                i += 2
            else:
                i += 1
        if not allow:                          # no --allow: write nothing
            return 0
        src = stdin if stdin is not None else sys.stdin
        buf = getattr(src, "buffer", None)
        raw = buf.read(1_000_000).decode("utf-8", "replace") if buf is not None else src.read(1_000_000)
        payload = json.loads(raw)
        now = now or datetime.datetime.now()
        line = build_line(payload, now, allow)
        if line:
            append_line(folder, line, now)
    except BaseException:                      # never raise: a hook must not fail or block a session
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
