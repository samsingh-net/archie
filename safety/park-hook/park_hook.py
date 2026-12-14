"""Archie Bridge park hook: while away mode is on, record an on-screen question or permission prompt and DENY it, so a session does not
freeze in a dialog while the owner is away. One command hook for two Claude Code events:

  PreToolUse with tool_name AskUserQuestion        (matcher AskUserQuestion)
  PermissionRequest for any tool

Command (the installer writes it; it starts python with a tiny wrapper that does nothing when this file is missing):
  python -I -c "<wrapper>" "<abs path>\\park_hook.py" "<repo>\\logs"      the LAST argument is the logs folder; the cwd is never used.

Away mode is the flag file <logs>\\bridge-away.json ({"on": true, "until": <epoch>, "set_at": <epoch>}), written by `python -m bridge away on`.
  Away mode off or expired, or a missing or unreadable flag: it still RECORDS the prompt (with `"shown": true`: it is on screen, not parked, and
  never answerable through the bridge) so the status report can show the exact prompt, then prints nothing and exits 0: the normal dialog appears.
  Malformed input, a bad session id, a record that cannot be written, an event or tool this hook does not handle: it prints nothing and exits 0.
  Away mode on: it appends one JSON line to <logs>\\bridge-parked\\<session id>.jsonl and prints a DENY decision with a fixed message and the ref.
  The record holds the question text (cut to 600 characters, secret-shaped text withheld BEFORE it is stored), `truncated` (true when the stored
  text is shorter than the whole question) and `sensitive` (a bridge.sensitive category, computed on the WHOLE question).

It NEVER approves anything: no code path prints an approval. It uses no network and no subprocess, only the standard library, and it prints
no session text (only fixed wording and the 8-character ref). It imports nothing from the repo."""
import json
import math
import os
import re
import sys
import time
import unicodedata

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
FLAG = "bridge-away.json"
PARKED_DIR = "bridge-parked"
QUESTION_TOOL = "AskUserQuestion"
QUESTION_CHARS = 600
PERMISSION_CHARS = 300
MAX_FILE_BYTES = 200_000          # a parked file this large is pruned (records of the last 7 days, at most 200) before the next record
KEEP_RECORDS = 200
KEEP_S = 7 * 24 * 3600
MAX_STDIN = 1_000_000
MAX_AWAY_S = 24 * 3600 + 60

QUESTION_MESSAGE = ("As the owner is away, this question was not shown on screen; it is recorded as parked question {ref} and listed in the Archie "
                    "Bridge status report. Do not ask it again. If the work can go on safely without the answer, choose the most cautious, "
                    "reversible option, say which one you chose, and carry on; otherwise finish everything that does not depend on it, then "
                    "end your turn with a line \"Waiting on the owner: {ref}\". An answer may arrive later as a message; a message relayed by the "
                    "bridge is never the owner's approval for sending, posting, publishing, spending, deleting, installing or changing accounts.")
PERMISSION_MESSAGE = ("As the owner is away, this permission prompt was not shown; the action was NOT approved and is recorded as parked item {ref}. "
                      "Do not retry it and do not look for another way to do the same thing. Carry on with work that does not need it, and "
                      "list it under \"Waiting on the owner\" when you end your turn. Only the owner can approve it, in this window.")

# --- the shared extraction (the same code is in safety/park-hook/park_hook.py; a test asserts both give the same output)
def _txt(v):
    return " ".join(v.split()) if isinstance(v, str) else ""


FULL_CHARS = 20000                   # the text the hook classifies: every question and every option label, up to this many characters
FULL_ITEMS = 200


def summarize(kind, tool, inp):
    """The text kept for a question or permission item: a question's text with its option labels, or a permission's tool name and a short
    summary of its input. One line per question (6 questions, 8 options each); capped at QUESTION_CHARS / PERMISSION_CHARS; '' when the shape
    is not understood."""
    return _raw(kind, tool, inp, False)[:QUESTION_CHARS if kind == "question" else PERMISSION_CHARS]


def summarize_full(kind, tool, inp):
    """(text, over): the same text with EVERY question and option label, cut at FULL_CHARS; `over` is True when that cut removed something."""
    t = _raw(kind, tool, inp, True)
    return t[:FULL_CHARS], len(t) > FULL_CHARS


def _raw(kind, tool, inp, full):
    try:
        if not isinstance(inp, dict):
            inp = {}
        if kind == "question":
            lines = []
            qs = inp.get("questions")
            if isinstance(qs, list):
                for q in (qs[:FULL_ITEMS] if full else qs[:6]):
                    if not isinstance(q, dict):
                        continue
                    head, text = _txt(q.get("header")), _txt(q.get("question"))
                    labels = []
                    opts = q.get("options")
                    if isinstance(opts, list):
                        for o in (opts[:FULL_ITEMS] if full else opts[:8]):
                            lab = _txt(o.get("label") if isinstance(o, dict) else o)
                            if lab:
                                labels.append(lab)
                    line = (head + ": " if head and text else head) + text
                    if line and labels:
                        line += " [options: " + " | ".join(labels) + "]"
                    if line:
                        lines.append(line)
            elif _txt(inp.get("question")):
                lines.append(_txt(inp.get("question")))
            return "\n".join(lines)
        name = _txt(tool)[:60] or "tool"
        if tool in ("Bash", "PowerShell"):
            detail = _txt(inp.get("command"))
        elif tool in ("Write", "Edit", "MultiEdit", "Read", "NotebookEdit"):
            detail = _txt(inp.get("file_path"))
        elif tool == "WebFetch":
            detail = _txt(inp.get("url"))
        else:
            detail = "input fields: " + ", ".join(sorted(_txt(k)[:30] for k in inp)[:10]) if inp else ""
        return name + (": " + detail if detail else "")
    except Exception:
        return ""


def option_lists(inp):
    """(lists, cut): the option labels of each question that has text, in order: [[label, ...], ...] (labels cut to 120 characters, at most 8 per
    question, at most 6 questions); `cut` is True when anything was left out. ([], True) when the shape is not understood."""
    try:
        if not isinstance(inp, dict) or not isinstance(inp.get("questions"), list):
            return [], not isinstance(inp, dict) or "questions" in inp
        out, cut = [], len(inp["questions"]) > 6
        for q in inp["questions"][:6]:
            if not isinstance(q, dict) or not (_txt(q.get("header")) or _txt(q.get("question"))):
                continue
            labels = []
            opts = q.get("options")
            if isinstance(opts, list):
                cut = cut or len(opts) > 8
                for o in opts[:8]:
                    lab = _txt(o.get("label") if isinstance(o, dict) else o)
                    if lab:
                        cut = cut or len(lab) > 120
                        labels.append(lab[:120])
            out.append(labels)
        return out, cut
    except Exception:
        return [], True
# --- end of the shared extraction

# --- the shared classifier (the same code is in park_hook.py)
MAX_CHARS = 20000

# (category, pattern) in the order they are checked; the first hit decides the word.
_RULES = (
    ("posting", r"\b(?:post(?:s|ed|ing)?|publish(?:es|ed|ing)?|unpublish(?:es|ed|ing)?|repost(?:s|ed|ing)?|upload(?:s|ed|ing)?|"
                r"tweet(?:s|ed|ing)?|send(?:s|ing)?|sent|e-?mail(?:s|ed|ing)?|mail(?:s|ed|ing)?|dm(?:s|ed)?|submit(?:s|ted|ting)?|"
                r"appl(?:y|ies|ied|ying)|applications?|share(?:s|d)?|sharing|repl(?:y|ies|ied|ying)|notify|notifies|notified|notifying|"
                r"invit(?:e|es|ed|ing)|forward(?:s|ed|ing)?|announc(?:e|es|ed|ing|ement)|slack|whatsapp|telegram|discord|twitter|linkedin|"
                r"facebook|instagram|reddit|"
                r"messag(?:e|es|ed|ing)\s+(?:the\s+(?:client|customer|user|team|boss|manager|vendor)|him|her|them|someone|somebody|us|me|everyone|all)|"
                r"(?:text|texts|texted|call|calls|called|ring|phone)\s+(?:someone|somebody|him|her|them|us|me|the\s+(?:client|customer|user|team|boss|manager|vendor)))\b"),
    ("spending", r"\b(?:pay(?:s|ing|ment|ments)?|prepay(?:s|ing|ment)?|paid|buy(?:s|ing)?|bought|purchase(?:s|d|ing)?|spend(?:s|ing)?|spent|"
                 r"charg(?:e|es|ed|ing)|subscribe(?:s|d)?|unsubscribe(?:s|d)?|subscriptions?|order(?:s|ed|ing)?|check-?out|billing|bills?|"
                 r"credit\s+cards?|refund(?:s|ed|ing)?|trad(?:e|es|ed|ing)|transfer(?:s|red|ring)?|donat(?:e|es|ed|ing|ion|ions)|"
                 r"book(?:s|ed|ing)?|cancel(?:s|led|ed|ling|ing)?|renew(?:s|ed|ing|al)?|upgrad(?:e|es|ed|ing)|money|funds|invoices?|"
                 r"wir(?:e|es|ed|ing)\s+(?:the\s+|some\s+|\d+\s+)?(?:money|funds|cash|payment)|usd|eur|gbp|dollars?|euros?)\b"
                 r"|[$€£]\s?\d|\d\s?[$€£]"),
    ("accounts", r"\b(?:accounts?|sign(?:ed|ing)?[\s-]?(?:in|up)|log(?:ged|ging)?[\s-]?in|login|passwords?|passphrases?|tokens?|"
                 r"api[\s_-]?keys?|credentials?|2fa|otp|verification\s+codes?|permission\s+modes?|bypass(?:es|ed|ing)?|"
                 r"approv(?:e|es|ed|ing|al)|grant(?:s|ed|ing)?|allo(?:w(?:s|ed|ing)?)|authori[sz](?:e|es|ed|ing|ation)|"
                 r"register(?:s|ed|ing)?|revok(?:e|es|ed|ing)|sudo|ssh|secrets?|private\s+keys?|gpg)\b"),
    ("deleting", r"\b(?:delet(?:e|es|ed|ing)|remov(?:e|es|ed|ing)|eras(?:e|es|ed|ing)|wip(?:e|es|ed|ing)|purg(?:e|es|ed|ing)|"
                 r"drop(?:s|ped|ping)?\s+(?:the\s+)?(?:table|database|schema|collection)|rm|rmdir|reset\s+--hard|git\s+clean|clean\s+-\w+|"
                 r"force[\s-]?push(?:es|ed|ing)?|push\s+--force|overwrit(?:e|es|ing|ten)|overwrote|uninstall(?:s|ed|ing)?|"
                 r"empt(?:y|ies|ied|ying)\s+(?:the\s+)?(?:trash|recycle)|kill(?:s|ed|ing)?|shut\s?down|format(?:s|ted|ting)?|"
                 r"destroy(?:s|ed|ing)?|trash(?:es|ed|ing)?|discard(?:s|ed|ing)?)\b"),
    ("installing", r"\b(?:install(?:s|ed|ing|ation)?|download(?:s|ed|ing)?|merg(?:e|es|ed|ing)|deploy(?:s|ed|ing|ment)?|"
                   r"releas(?:e|es|ed|ing)|push(?:es|ed|ing)?|ship(?:s|ped|ping)?|go(?:es|ing)?\s+live|launch(?:es|ed|ing)?|"
                   r"promot(?:e|es|ed|ing)|prod|production|(?:curl|wget)\b[^|\n]{0,300}\|\s*(?:sudo\s+)?(?:ba|z|da)?sh)\b"),
)
_COMPILED = tuple((cat, re.compile(rx, re.I)) for cat, rx in _RULES)
CATEGORIES = tuple(cat for cat, _ in _RULES) + ("unreadable",)

# strong stems, searched without word borders in copies of the text from which every separator is removed and digits read as letters
_STEMS = (("posting", ("post", "publish", "send", "tweet", "upload", "email")), ("spending", ("pay", "buy", "purchase")),
          ("deleting", ("delete",)), ("installing", ("deploy", "install")), ("accounts", ("password",)))
_STEM_RX = tuple((cat, re.compile("|".join(stems))) for cat, stems in _STEMS)
_LEET_L = str.maketrans("013457", "oleast")          # 1 as l
_LEET_I = str.maketrans("013457", "oieast")          # 1 as i

# look-alike letters (Cyrillic, Greek) -> Latin; both cases are mapped
_PAIRS = ("аa", "еe", "оo", "рp", "сc", "уy", "хx", "кk", "мm", "нh", "тt", "вb",
          "іi", "јj", "ѕs", "ԁd", "єe", "αa", "οo", "ρp", "νv", "τt", "υu",
          "ιi", "κk", "εe", "βb", "ηn", "χx", "ςs", "ωw", "γy", "μu")
_LOOK = {}
for _p in _PAIRS:
    _LOOK[ord(_p[0])] = _p[1]
    _LOOK[ord(_p[0].upper())] = _p[1].upper()
_SPLIT = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])")
_RUN = re.compile(r"(?<![a-z])[a-z](?: [a-z])+(?![a-z])")


def _fold(text):
    """NFKC, invisible characters out, control characters as spaces, accents out (NFKD, no combining marks), look-alikes mapped to Latin."""
    t = unicodedata.normalize("NFKC", text)
    t = "".join((" " if unicodedata.category(c) == "Cc" else c) for c in t if unicodedata.category(c) not in ("Cf", "Mn", "Me"))
    t = "".join(c for c in unicodedata.normalize("NFKD", t) if unicodedata.category(c) != "Mn")
    return t.translate(_LOOK)


def _variants(text):
    t = _fold(text[:MAX_CHARS])
    plain = t.lower()
    split = re.sub(r"[_\-./\\]+", " ", t)
    split = _SPLIT.sub(" ", split).lower()
    joined = _RUN.sub(lambda m: m.group().replace(" ", ""), " ".join(split.split()))
    squash = re.sub(r"[^a-z0-9]+", "", plain)
    return plain, split, joined, squash


def classify(text):
    """None when nothing in `text` touches a decision only the owner makes, else one of CATEGORIES (a keyword list: see the module docstring)."""
    plain, split, joined, squash = _variants(str(text if text is not None else ""))
    for cat, rx in _COMPILED:
        if any(rx.search(v) for v in (plain, split, joined)):
            return cat
    for cat, rx in _STEM_RX:
        if any(rx.search(v) for v in (squash, squash.translate(_LEET_L), squash.translate(_LEET_I))):
            return cat
    if not re.search(r"[a-z]", plain) or any(c.isalpha() and ord(c) > 127 for c in plain):
        return "unreadable"
    return None
# --- end of the shared classifier

# --- secret-shaped text is withheld before anything is stored (small linear patterns; the bridge cleans again when it shows the text)
_SECRETS = (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"), re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), re.compile(r"\bAKIA[0-9A-Z]{12,}"),
            re.compile(r"\b[Bb]earer\s+[A-Za-z0-9._~+/=\-]{12,}"),
            re.compile(r"\b([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD)[A-Za-z0-9_]*)\s*[=:]\s*\S+", re.I))


def withhold(s):
    s = s[:MAX_CHARS]
    for rx in _SECRETS[:4]:
        s = rx.sub("[withheld]", s)
    return _SECRETS[4].sub(lambda m: m.group(1) + "=[withheld]", s)


def clean_input(v, depth=0):
    """A copy of the tool input in which every string went through `withhold` (at most 5 levels deep and 2000 items)."""
    if isinstance(v, str):
        return withhold(v)
    if depth > 5:
        return None
    if isinstance(v, dict):
        return {str(k)[:60]: clean_input(x, depth + 1) for k, x in list(v.items())[:200]}
    if isinstance(v, list):
        return [clean_input(x, depth + 1) for x in v[:2000]]
    return v if isinstance(v, (int, float, bool)) or v is None else None


def is_away(logs, now):
    """True while the flag file says on, `until` is in the future and `until` is at most 24 hours after `set_at`."""
    try:
        path = os.path.join(logs, FLAG)
        if os.path.getsize(path) > 4096:
            return False
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        until, set_at = d.get("until"), d.get("set_at")
        for v in (until, set_at):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return False
        return (d.get("on") is True and now < until and 0 < until - set_at <= MAX_AWAY_S and set_at <= now + 60
                and until - now <= MAX_AWAY_S)
    except Exception:
        return False


def decision(event, ref, kind):
    """The JSON object to print: always a deny."""
    message = (QUESTION_MESSAGE if kind == "question" else PERMISSION_MESSAGE).format(ref=ref)
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": message}}
    return {"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": {"behavior": "deny", "message": message}}}


def prune(path, now):
    """Rewrite an over-size parked file atomically with only the records of the last 7 days (at most the newest 200). True when it is small enough."""
    try:
        with open(path, "rb") as f:
            lines = f.read(4_000_000).decode("utf-8", errors="replace").split("\n")
        recs, void = [], set()
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and isinstance(d.get("ref"), str):
                if d.get("void") is True:
                    void.add(d["ref"])
                elif isinstance(d.get("t"), (int, float)) and not isinstance(d.get("t"), bool) and now - d["t"] <= KEEP_S:
                    recs.append(d)
        keep = [json.dumps(d, ensure_ascii=False) for d in recs if d["ref"] not in void][-KEEP_RECORDS:]
        while keep and sum(len(k.encode("utf-8")) + 2 for k in keep) > MAX_FILE_BYTES:      # still too big: drop the older half (one record alone: drop it)
            keep = keep[len(keep) // 2:] if len(keep) > 1 else []
        tmp = path + f".tmp-{os.getpid()}"
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write("".join(k + "\n" for k in keep))
            os.replace(tmp, path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        return os.path.getsize(path) <= MAX_FILE_BYTES
    except Exception:
        return False


def handle(logs, data, now, away=True):
    """(JSON object to print or None, ref, record file path), or None when nothing was recorded. The record is on disk before this returns.
    Away mode on: the record has `shown: false` and the object is a deny. Away mode off: the record has `shown: true` (the prompt is on screen,
    not parked) and there is nothing to print, so the normal dialog appears."""
    if not isinstance(data, dict):
        return None
    event, tool = data.get("hook_event_name"), data.get("tool_name")
    if not isinstance(tool, str) or event not in ("PreToolUse", "PermissionRequest"):
        return None
    if event == "PreToolUse" and tool != QUESTION_TOOL:
        return None
    sid = data.get("session_id")
    if not isinstance(sid, str) or not UUID_RE.fullmatch(sid):
        return None
    kind = "question" if tool == QUESTION_TOOL else "permission"
    inp = clean_input(data.get("tool_input"))
    text = summarize(kind, tool, inp)
    if not text:
        return None
    full, over = summarize_full(kind, tool, inp)
    sensitive = classify(full) or ""
    options, ocut = option_lists(inp) if kind == "question" else ([], False)
    cwd, agent = data.get("cwd"), data.get("agent_type")
    ref = os.urandom(4).hex()
    rec = {"ref": ref, "t": now, "kind": kind, "tool": tool[:60], "text": text, "truncated": bool(over or ocut or full != text),
           "sensitive": sensitive, "options": options, "shown": not away, "cwd": cwd[:300] if isinstance(cwd, str) else "", "agent": agent[:60] if isinstance(agent, str) else ""}
    folder = os.path.join(logs, PARKED_DIR)
    path = os.path.join(folder, sid.lower() + ".jsonl")
    try:
        os.makedirs(folder, exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > MAX_FILE_BYTES and not prune(path, now):
            return None
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError:
        return None
    return (decision(event, ref, kind) if away else None), ref, path


def main(argv, stdin=None, stdout=None, now=None):
    """Always 0. Prints at most one JSON object."""
    try:
        if len(argv) < 2 or not argv[-1]:
            return 0
        logs = argv[-1]
        t = time.time() if now is None else now
        away = is_away(logs, t)                                  # off or unreadable: the prompt is still recorded (as `shown`), nothing is printed
        src = stdin if stdin is not None else getattr(sys.stdin, "buffer", sys.stdin)         # bytes: under `python -I` the locale encoding is cp1252
        raw = src.read(MAX_STDIN)
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        got = handle(logs, json.loads(raw), t, away)
        if got is not None and got[0] is not None:
            out, ref, path = got
            try:
                dst = stdout if stdout is not None else sys.stdout
                dst.write(json.dumps(out))
                dst.flush()
            except Exception:
                try:                                           # the decision was not printed: the item must not be listed as parked
                    with open(path, "a", encoding="utf-8", newline="\n") as f:
                        f.write(json.dumps({"ref": ref, "void": True}) + "\n")
                except Exception:
                    pass
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
