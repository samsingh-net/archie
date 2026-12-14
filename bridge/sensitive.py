"""Which questions and answers only the owner may decide: `classify(text)` is None or one short fixed category word.

Used by the `answer` action and by the park hook: a parked question (or its answer) that touches posting, spending, accounts, deleting or
installing is never relayed by the bridge; it waits for the owner.

THIS IS A KEYWORD LIST, NOT A GUARANTEE: a wording it does not list can get through. It leans to false alarms (a false alarm only means the owner
answers; about half of ordinary questions with words like remove, merge, format, apply, order, reply, share or allow wait for the owner by design),
and the wrapper line on every relayed message still says that a relayed message is never the owner's yes. Before matching, the text is folded:
Unicode compatibility forms, accents and invisible characters removed, common Cyrillic and Greek look-alike letters turned into Latin ones,
`_ - . /` read as spaces, camelCase and letter/digit joins split, and runs of single letters ("p o s t") joined. A second set of copies is
searched for the strong stems (post, publish, send, delete, pay, buy, deploy, install, password ...): all separators removed ("po-st", "pu.blish")
and digits read as look-alike letters ("p0st", "pub1ish"). Text without any ASCII letter (emoji only, empty) or with letters outside the Latin
alphabet is answered "unreadable" (so it goes to the owner). Every pattern is linear (no nested quantifiers).

The block between the two marker lines is duplicated in safety/park-hook/park_hook.py (a test asserts both give the same answers):
change both together."""
import re
import unicodedata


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
