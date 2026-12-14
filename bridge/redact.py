"""One function, `clean(text)`, for everything the bridge writes to the vault (results and log lines).

Order: input cut to MAX_INPUT characters, made safe to encode (lone surrogates), control characters out, secret rules (each match becomes
`<redacted:kind>`), then bridge.mailbox.Redactor (home path, e-mail addresses, user name). Pure text in, text out: no file or network access.

Every rule is linear or bounded: no nested or unbounded quantifiers on overlapping classes, and a rule only starts at a token start
(look-behind). tests.test_bridge times each rule on 200 KB of adversarial text. Redaction is pattern based: it cannot stop a session from
paraphrasing, spacing out or re-encoding a secret, and it misses user/password pairs such as `word / Secret123!` (see docs/bridge.md,
Known limits)."""
import math
import re

from bridge.mailbox import Redactor

from .text import harden

MAX_INPUT = 200_000
PEM_MAX_BLOCK = 20_000          # a private key block is looked for up to this far after its header
PEM_MAX_UNTERMINATED = 4_000    # a header with no END line: redact to the next blank line, at most this many characters
MAX_ENTROPY_SAMPLE = 4_000

# ---------------------------------------------------------------------------------------------------------------- private keys
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----")
_PEM_END = re.compile(r"-----END [A-Z ]{0,30}PRIVATE KEY-----")
_BLANK = re.compile(r"\n[ \t>]*\n")


def _private_key(text):
    """A PEM private key block becomes one marker. With no END line the redaction stops at the next blank line, or after at most
    PEM_MAX_UNTERMINATED characters, so one stray header cannot swallow the rest of the text."""
    out, pos = [], 0
    while True:
        m = _PEM_BEGIN.search(text, pos)
        if not m:
            break
        out.append(text[pos:m.start()])
        e = _PEM_END.search(text, m.end(), m.end() + PEM_MAX_BLOCK)
        if e:
            end = e.end()
        else:
            b = _BLANK.search(text, m.end(), m.end() + PEM_MAX_UNTERMINATED)
            end = b.start() if b else min(len(text), m.end() + PEM_MAX_UNTERMINATED)
        out.append("<redacted:private-key>")
        pos = end
    out.append(text[pos:])
    return "".join(out)


# ---------------------------------------------------------------------------------------------------------------- simple rules
def _plain(kind, rx):
    rep = f"<redacted:{kind}>"
    return lambda t: rx.sub(rep, t)


def _keep_prefix(kind, rx):
    rep = f"<redacted:{kind}>"
    return lambda t: rx.sub(lambda m: m.group(1) + rep, t)


_URL_CRED = re.compile(r"(?<=://)[^\s/:@]{1,100}:[^\s/@]{1,200}(?=@)")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
_ANTHROPIC = re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}")
_OPENAI = re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")
_GITHUB = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})")
_AWS = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")
_GOOGLE = re.compile(r"\bAIza[0-9A-Za-z_-]{35}")
_SLACK = re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")
_STRIPE = re.compile(r"\b(?:sk|rk|pk)_live_[A-Za-z0-9]{10,}")
_BEARER = re.compile(r"\b(Bearer\s{1,10})[A-Za-z0-9._~+/=-]{20,}", re.I)
_DISCORD = re.compile(r"(?<![A-Za-z0-9_-])[MNO][A-Za-z0-9_-]{23,25}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,38}(?![A-Za-z0-9_-])")
_KEY_HEX = re.compile(r"\bkey-[0-9a-fA-F]{32}\b")
_BASIC = re.compile(r"\b(Authorization[ \t]{0,3}:[ \t]{0,3}Basic[ \t]{1,5})[A-Za-z0-9+/=]{6,}", re.I)
_QUERY = re.compile(r"([?&](?:access_token|api_key|apikey|signature|password|secret|token|code|sig|pwd|key)=)[^&\s'\"#<>]{4,}", re.I)

# ---------------------------------------------------------------------------------------------------------------- assignments
# `name = value`, where the NAME contains the keyword as a whole component (separated by _ - . or the start/end of the name):
# auth_token, api_key, password, client_secret, token. Not author, authentication, authority, tokens. Every quantifier is bounded,
# and the rule only starts at the beginning of a name (look-behind), so repeated keywords cannot make it super-linear.
_KEYWORD = r"(?:password|passwd|passphrase|pwd|pass|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|credentials?|auth)"
_ASSIGN = re.compile(
    r"(?<![A-Za-z0-9])((?:[A-Za-z0-9]{1,20}[_.-]){0,3}" + _KEYWORD + r"(?:[_.-][A-Za-z0-9]{1,20}){0,3})(?![A-Za-z0-9])"
    r"(['\"]?[ \t]{0,5}[:=][ \t]{0,5}['\"]?)([^\s'\"]{4,})", re.I)
_EXACT_PASSWORD_NAMES = frozenset(("pass", "password", "passwd", "pwd"))      # these keys alone are redacted from 4 characters; others from 6
_NOT_SECRET_SUFFIX = {"count", "counts", "limit", "max", "min", "total", "used", "usage", "budget", "length", "len", "size", "ttl", "expires",
                      "expiry", "type", "url", "uri", "name", "file", "path", "dir", "id"}
# Env style (upper case): DB_PASS=..., PGPASSWORD <value>, API_SECRET: ..., GH_TOKEN=...
_ENV = re.compile(r"(?<![A-Za-z0-9_])([A-Z][A-Z0-9_]{0,40}?(?:PASSWORD|PASSWD|PASS|PWD|SECRET|TOKEN|KEY))(?![A-Za-z0-9])"
                  r"(['\"]?[ \t]{0,3}[:=][ \t]{0,3}['\"]?|[ \t]{1,3})([^\s'\"]{4,})")
_ENV_EXACT = ("PASSWORD", "PASSWD", "PASS", "PWD")

# ---------------------------------------------------------------------------------------------------------------- cookies, prose, netrc, YAML
_SKIP = r"(?!<redacted:|\(redacted:|\[withheld:)"      # a placeholder (also one forged by a session, see withhold_secrets) is never "the value"
# A Cookie / Set-Cookie header: only AS A HEADER: at the start of a line (after optional spaces and quote marks) or right after a quote
# character (curl -H 'Cookie: ...'), and followed by a name=value pair. Everything after the colon up to the end of the line (bounded).
# "Cookie: 2 cups flour" and "cookie: chocolate chip" are prose and stay.
_COOKIE_HDR = re.compile(r"((?:^[ \t>|*-]{0,8}|(?<=['\"]))(?:Set-)?Cookie[ \t]{0,3}:[ \t]{0,3})(?=[A-Za-z0-9_.%-]{1,100}=)" + _SKIP
                         + r"([^\r\n]{4,2000})", re.I | re.M)
# A cookie pair outside a header: csrftoken=, sessionid=, __Secure-...=, __Host-...=
_COOKIE_PAIR = re.compile(r"(?<![A-Za-z0-9_-])((?:csrftoken|sessionid|__Secure-[A-Za-z0-9_.-]{1,60}|__Host-[A-Za-z0-9_.-]{1,60})=)" + _SKIP
                          + r"([^\s;,'\"<>]{4,500})", re.I)
# Prose: "password is X", "password: X", "pwd = X" (one token of 4+ characters after the label; the label stays)
_PW_PROSE = re.compile(r"(?<![A-Za-z0-9_])((?:password|passwd|pwd)(?:[ \t]{1,5}(?:is|are|was)[ \t]{1,5}|[ \t]{0,3}[:=][ \t]{0,3}))" + _SKIP
                       + r"([^\s'\"<>]{4,200})", re.I)
# netrc: `login <x> password <value>` and a bare `password <value>` / `passwd <value>` / `pwd <value>`
_PW_SPACE = re.compile(r"(?<![A-Za-z0-9_])((?:login[ \t]{1,5}[^\s'\"<>]{1,100}[ \t]{1,5})?(?:password|passwd|pwd)[ \t]{1,5})" + _SKIP
                       + r"([^\s'\"<>]{4,200})", re.I)
# YAML: a `password:` / `secret:` / `token:` / `api_key:` line with nothing after the colon, the value on the next line
_YAML_NEXT = re.compile(r"(?<![A-Za-z0-9])((?:[A-Za-z0-9]{1,20}[_.-]){0,3}(?:password|passwd|secret|token|api[_-]?key|apikey)"
                        r"(?:[_.-][A-Za-z0-9]{1,20}){0,3})(['\"]?[ \t]{0,3}:[ \t]{0,3}\r?\n[ \t>]{1,40}['\"]?)" + _SKIP + r"([^\s'\"<>]{4,300})", re.I)
_PATH_START = re.compile(r"[/\\~]|\.{1,2}[/\\]|[A-Za-z]:[/\\]")
_TRAIL = ".,;:!?)"
# values that are plain status words, never a secret (`pass: true`, `pass=done`, `secret: required`)
_NOT_VALUES = frozenset(("true", "false", "yes", "no", "none", "null", "done", "required", "optional", "changed", "rotated"))
_TEST_PATH = re.compile(r"[\w./\\-]+::|[\w./\\-]+\.(?:py|js|ts|tsx|jsx|rb|go|rs|java|cs|php|test|spec)(?![\w])", re.I)


def _plain_word(value):
    """True when the value (trailing punctuation stripped) looks like an ordinary dictionary word and not a secret: under 12 characters and
    only letters with no capital inside it (a first capital is fine). A digit, a symbol, a lower-then-upper change inside the token, or a
    length of 12 and more makes it NOT plain. A path is never a secret here either."""
    v = str(value).rstrip(_TRAIL)
    if _PATH_START.match(v):
        return True
    if len(v) >= 12:
        return False
    return not (re.search(r"[^A-Za-z]", v) or re.search(r"[a-z][A-Z]", v))


_PROSE_WORDS = frozenset(("required", "wrong", "correct", "incorrect", "invalid", "empty", "missing", "stored", "hidden", "reset", "changed",
                          "expired", "same", "blank", "none", "null", "unknown", "hashed", "encrypted", "unset", "strong", "weak", "long",
                          "short", "this", "that", "then", "with", "from", "your", "here", "below", "above", "used", "ready", "fine"))

# ---------------------------------------------------------------------------------------------------------------- hex and entropy
_HEX = re.compile(r"(?<![A-Za-z0-9_-])(?:[0-9a-fA-F]{40,}|[0-9a-fA-F]{32})(?![A-Za-z0-9_-])")
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])")
_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ID_WORD = re.compile(r"\b(?:commit|sha\d*|md5|hash|id|checksum|digest)\b", re.I)
_WORD_RUN = re.compile(r"[A-Z]?[a-z]{3,}")
_SEGMENT = re.compile(r"[-_/]")
_URL_HOST = re.compile(r"[A-Za-z]{2,6}/")

_redactor = None


def entropy(s):
    """Shannon entropy in bits per character."""
    if not s:
        return 0.0
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in (s.count(ch) for ch in set(s)))


_KEYWORD_WORD = re.compile(r"(?<![A-Za-z0-9])" + _KEYWORD + r"(?![A-Za-z0-9])", re.I)


def _same_line_has_id_word(text, start, tok=""):
    """True when one of the words commit / sha / hash / id (and a few like them) stands before `start` in the same line (last 120 chars), so
    the token is probably an identifier and not a secret. Never an exemption when: the token has a `/` or `+` (a base64-like key such
    as an AWS secret key is not a commit id), or the same stretch also holds a secret keyword (password, secret, token, api_key ...)."""
    if "/" in tok or "+" in tok:
        return False
    seg = text[max(0, start - 120):start].rsplit("\n", 1)[-1]
    return bool(_ID_WORD.search(seg)) and not _KEYWORD_WORD.search(seg)


def _assign_sub(m):
    value = m.group(3)
    if value.startswith("<redacted:"):
        return m.group(0)
    last = re.split(r"[_.-]", m.group(1))[-1].lower()
    if last in _NOT_SECRET_SUFFIX:
        return m.group(0)
    if len(value) < 6 and m.group(1).lower() not in _EXACT_PASSWORD_NAMES:
        return m.group(0)                                 # 4-5 characters count only for pass / password / passwd / pwd
    if _ordinary_value(m.group(1), value):
        return m.group(0)
    return m.group(1) + m.group(2) + "<redacted:secret>"


def _ordinary_value(name, value):
    """An assignment whose value is a status word (`pass: true`), the folder `pwd` printed, or a test path after PASS."""
    if value.rstrip(_TRAIL).lower() in _NOT_VALUES:
        return True
    low = name.lower()
    if low == "pwd" and _PATH_START.match(value):
        return True
    return low == "pass" and bool(_TEST_PATH.match(value))


def _env_sub(m):
    name, sep, value = m.group(1), m.group(2), m.group(3)
    if value.startswith("<redacted:"):
        return m.group(0)
    if len(value) < 6 and name not in _ENV_EXACT:
        return m.group(0)
    if _ordinary_value(name, value):
        return m.group(0)
    if not re.search(r"[:=]", sep):
        # whitespace as the separator: only for a longer name (PGPASSWORD x) and a value that is not a plain word
        if name in ("PASSWORD", "PASSWD", "PASS", "PWD", "SECRET", "TOKEN", "KEY") or not re.search(r"[^A-Za-z]", value):
            return m.group(0)
    return name + sep + "<redacted:secret>"


def _assign(text):
    return _ASSIGN.sub(_assign_sub, text)


def _env(text):
    return _ENV.sub(_env_sub, text)


def _cookie(text):
    text = _COOKIE_HDR.sub(lambda m: m.group(1) + "<redacted:cookie>", text)
    return _COOKIE_PAIR.sub(lambda m: m.group(1) + "<redacted:cookie>", text)


def _prose_password(text):
    def sub(m):
        value = m.group(2)
        if value.lower().rstrip(_TRAIL) in _PROSE_WORDS or value.rstrip(_TRAIL).lower() in _NOT_VALUES:
            return m.group(0)
        if m.group(1).lower().startswith("pwd") and _PATH_START.match(value):       # the folder `pwd` printed
            return m.group(0)
        if re.search(r"(?:is|are|was)[ \t]*$", m.group(1), re.I) and _plain_word(value):       # "password is being reset": is / are / was + a plain word
            return m.group(0)
        return m.group(1) + "<redacted:secret>"
    return _PW_PROSE.sub(sub, text)


def _netrc(text):
    def sub(m):
        # `login <x> password <value>` and a bare `password <value>` alike: only when the value is not an ordinary word
        # ("password reset page", "login screen password field" and "Use the password manager." stay)
        if _plain_word(m.group(2)) or m.group(2).rstrip(_TRAIL).lower() in _NOT_VALUES:
            return m.group(0)
        return m.group(1) + "<redacted:secret>"
    return _PW_SPACE.sub(sub, text)


def _yaml_next_line(text):
    def sub(m):
        if re.split(r"[_.-]", m.group(1))[-1].lower() in _NOT_SECRET_SUFFIX:
            return m.group(0)
        if m.group(3).endswith(":") or m.group(3)[0] in "-#":         # `secretName:` (a key) or `- item` / `# note`, not a value
            return m.group(0)
        return m.group(1) + m.group(2) + "<redacted:secret>"
    return _YAML_NEXT.sub(sub, text)


def _hex(text):
    def sub(m):
        tok = m.group(0)
        if not (re.search(r"[0-9]", tok) and re.search(r"[a-fA-F]", tok)):
            return tok
        if _same_line_has_id_word(text, m.start(), tok):
            return tok
        return "<redacted:hex-secret>"
    return _HEX.sub(sub, text)


def _looks_like_words(tok):
    """kebab-case / snake_case / CamelCase names and paths: most of the token is made of ordinary lower-case words."""
    covered = sum(len(w.group(0)) for w in _WORD_RUN.finditer(tok))
    if covered >= 0.6 * len(tok):
        return True
    segs = [s for s in _SEGMENT.split(tok) if s]
    if len(segs) >= 4:
        alpha = sum(1 for s in segs if len(s) >= 3 and s.isalpha())
        if alpha >= 0.6 * len(segs):
            return True
    return False


def _entropy(text):
    def sub(m):
        tok = m.group(0)
        if _UUID.fullmatch(tok):
            return tok
        sample = tok[:MAX_ENTROPY_SAMPLE]
        if not (re.search(r"[A-Za-z]", sample) and re.search(r"[0-9]", sample)) or entropy(sample) < 4.0:
            return tok
        if _same_line_has_id_word(text, m.start(), tok):
            return tok
        if _URL_HOST.match(tok) and text[max(0, m.start() - 1):m.start()] in (".", ":"):
            return tok                                    # the path part of a URL such as github.com/org/repo/issues/12
        if _looks_like_words(tok):
            return tok
        return "<redacted:high-entropy>"
    return _CANDIDATE.sub(sub, text)


# (kind, function text -> text). Ordered: specific first, generic last. tests.test_bridge times every step on its own.
STEPS = [
    ("private-key", _private_key),
    ("url-credentials", _plain("url-credentials", _URL_CRED)),
    ("jwt", _plain("jwt", _JWT)),
    ("anthropic-key", _plain("anthropic-key", _ANTHROPIC)),
    ("openai-key", _plain("openai-key", _OPENAI)),
    ("github-token", _plain("github-token", _GITHUB)),
    ("aws-key", _plain("aws-key", _AWS)),
    ("google-key", _plain("google-key", _GOOGLE)),
    ("slack-token", _plain("slack-token", _SLACK)),
    ("stripe-key", _plain("stripe-key", _STRIPE)),
    ("bearer", _keep_prefix("bearer", _BEARER)),
    ("discord-token", _plain("discord-token", _DISCORD)),
    ("key-hex", _plain("key-hex", _KEY_HEX)),
    ("basic-auth", _keep_prefix("basic-auth", _BASIC)),
    ("query-secret", _keep_prefix("query-secret", _QUERY)),
    ("cookie", _cookie),
    ("yaml-next-line", _yaml_next_line),
    ("prose-password", _prose_password),
    ("netrc-password", _netrc),
    ("env-secret", _env),
    ("assignment", _assign),
    ("hex-secret", _hex),
    ("high-entropy", _entropy),
]


CHUNK = 1000


def _redact_chunked(redactor, t):
    """bridge.mailbox.Redactor has a quadratic e-mail pattern (a long run of letters with no '@' costs time squared). It is fed pieces of
    about CHUNK characters, cut at a space or line break when one is near, so 200 KB of adversarial text stays fast. (A hard cut can only
    happen inside a run of more than CHUNK/2 characters without any whitespace.)"""
    n = len(t)
    if n <= CHUNK:
        return redactor.redact(t)[0]
    out, pos = [], 0
    while pos < n:
        end = min(n, pos + CHUNK)
        if end < n:
            cut = max(t.rfind("\n", pos, end), t.rfind(" ", pos, end))
            if cut > pos + CHUNK // 2:
                end = cut + 1
        out.append(redactor.redact(t[pos:end])[0])
        pos = end
    return "".join(out)


_PLACEHOLDER = re.compile(r"<redacted:([a-z0-9-]{1,30})>")


def withhold_secrets(text):
    """(text, count) for a headless reply BEFORE it is cut and quoted: every secret-rule match (keys, tokens, passwords, private key
    blocks) is replaced by `[withheld:kind]`, on the whole reply, so a cut can never leave half a secret behind. The markers have no
    angle brackets, so the later clean() of the result leaves them as they are. Pattern based, like clean()."""
    t = str(text if text is not None else "")[:MAX_INPUT]
    t = t.encode("utf-8", "replace").decode("utf-8")
    t = _PLACEHOLDER.sub(lambda m: "(redacted:" + m.group(1) + ")", t)     # a placeholder forged by the session is not counted
    for _kind, fn in STEPS:
        t = fn(t)
    return _PLACEHOLDER.subn(lambda m: "[withheld:" + m.group(1) + "]", t)


def clean(text, redactor=None):
    """Text safe to write to the vault: cut to MAX_INPUT characters, safe to encode, control characters removed, secrets replaced by
    `<redacted:kind>`, home path / e-mails / user name masked. Call it exactly once per text that is written."""
    global _redactor
    t = str(text if text is not None else "")
    cut = len(t) > MAX_INPUT
    if cut:
        t = t[:MAX_INPUT]
    t = t.encode("utf-8", "replace").decode("utf-8")        # a lone surrogate becomes "?" instead of failing the write
    t = harden(t)       # NFKC, invisible (Cf) characters and controls out, THEN the tag lookalikes escaped: nothing stripped can rebuild a tag
    if len(t) > MAX_INPUT:                                   # NFKC can expand a few characters
        t, cut = t[:MAX_INPUT], True
    for _kind, fn in STEPS:
        t = fn(t)
    if redactor is None:
        if _redactor is None:
            _redactor = Redactor()
        redactor = _redactor
    t = _redact_chunked(redactor, t)
    if cut:
        t += f"\n[cut: the text was longer than {MAX_INPUT} characters]"
    return t
