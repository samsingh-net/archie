"""Subagent summary cap for Claude Code (SubagentStop event). Optional: nothing runs it until the owner adds it to a settings file.

    python subagent_cap_hook.py [--max-chars N]          (the hook JSON arrives on stdin)

When a subagent is about to stop, its final message is measured (tokens are estimated as characters / 4; the default limit is 2,000
tokens = 8,000 characters). Over the limit, and `stop_hook_active` is not true: the hook blocks ONCE, with a fixed reason that tells the
subagent to write the full report to a file and reply again with a short summary that keeps every pass/fail result and the absolute paths of the report and evidence files. In every other case
(short message, `stop_hook_active` true, message not found, bad input) it allows the stop: it never loops and never raises.

- The final message comes from `last_assistant_message`; if that field is missing, from the end of `agent_transcript_path` (a JSONL file).
  A report delivered through the `SubagentHandback` tool (its `message` input, per the docs) is read from the end of the same transcript; the
  longer of the two is measured.
- Block shape: JSON on stdout, `{"decision": "block", "reason": "..."}`, exit 0. Allow: no output, exit 0.
- Standard library only. It writes nothing, sends nothing, opens no network connection. The message text is never echoed.
"""
import json
import os
import sys

DEFAULT_MAX_CHARS = 8000                      # 2,000 tokens at 4 characters per token
READ_BYTES = 1_000_000                        # how much of the end of a transcript is read when the message field is missing
REASON = ("Your report is over 2,000 tokens. Write the full report to a file in your scratch or temp folder (never inside a protected "
          "folder), then reply again with a summary under 2,000 tokens that keeps every pass/fail result with its real numbers and "
          "gives the absolute paths of the full report and of any evidence files. If you cannot write files, reply with the shortened "
          "summary only and say the full report was not saved.")
HANDBACK = "SubagentHandback"


def parse_args(argv):
    """The --max-chars value (a positive integer), or the default."""
    limit = DEFAULT_MAX_CHARS
    for i, a in enumerate(argv):
        v = None
        if a == "--max-chars" and i + 1 < len(argv):
            v = argv[i + 1]
        elif a.startswith("--max-chars="):
            v = a.split("=", 1)[1]
        if v is not None:
            try:
                n = int(v)
                if n > 0:
                    limit = n
            except ValueError:
                pass
    return limit


def _text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


def _tail_rows(path):
    """The parsed JSON rows of the last READ_BYTES of a JSONL file, newest first (bad lines skipped); [] when unreadable."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            f.seek(max(0, size - READ_BYTES))
            data = f.read().decode("utf-8", errors="replace")
    except (OSError, ValueError, TypeError):
        return []
    rows = []
    for line in reversed(data.splitlines()):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def last_text_from_transcript(path):
    """The text of the last assistant row of a JSONL transcript, or None. Reads only the end of the file."""
    for row in _tail_rows(path):
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        if row.get("type") == "assistant" or msg.get("role") == "assistant":
            t = _text_of(msg.get("content"))
            if t.strip():
                return t
    return None


def handback_text(path):
    """The report of the LAST `SubagentHandback` tool_use in the end of a transcript: the docs name its input field `message`; defensively,
    the longest string field of the input is used. None when there is no such call."""
    for row in _tail_rows(path):
        msg = row.get("message") if isinstance(row.get("message"), dict) else row
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for b in reversed(content):
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == HANDBACK and isinstance(b.get("input"), dict):
                strs = [v for v in b["input"].values() if isinstance(v, str)]
                m = b["input"].get("message")
                return m if isinstance(m, str) and len(m) >= max(map(len, strs), default=0) else max(strs, key=len, default="")
    return None


def final_messages(payload):
    """The texts to measure: `last_assistant_message` (or the transcript's last assistant text when that field is not a string) and the
    last SubagentHandback report in the transcript."""
    out = []
    p = payload.get("agent_transcript_path")
    p = os.path.expanduser(p) if isinstance(p, str) and p else None
    m = payload.get("last_assistant_message")
    if isinstance(m, str):
        out.append(m)
    elif p:
        t = last_text_from_transcript(p)
        if t is not None:
            out.append(t)
    if p:
        h = handback_text(p)
        if h is not None:
            out.append(h)
    return out


def decide(payload, max_chars):
    """The JSON object to print (a block), or None (allow)."""
    if not isinstance(payload, dict):
        return None
    ev = payload.get("hook_event_name")
    if ev is not None and ev != "SubagentStop":
        return None
    if payload.get("stop_hook_active") is True:
        return None
    if max([len(m) for m in final_messages(payload)], default=0) <= max_chars:
        return None
    return {"decision": "block", "reason": REASON}


def main(argv=None, stdin=None, stdout=None):
    try:
        argv = sys.argv[1:] if argv is None else argv
        stdin = stdin or sys.stdin
        stdout = stdout or sys.stdout
        try:
            payload = json.loads(stdin.read())
        except Exception:
            return 0
        out = decide(payload, parse_args(argv))
        if out:
            stdout.write(json.dumps(out) + "\n")
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
