"""One shared text hardener for everything that carries task, session or reply text: `harden(text)`.

Order: Unicode NFKC (fullwidth `＜` becomes `<`), then every character of category Cf (zero-width space and joiners, U+2060 word joiner,
U+00AD soft hyphen, U+FEFF, right-to-left marks and overrides ...), every combining mark (Mn, Me: variation selectors, U+034F, accents)
and the blank filler characters (Hangul fillers, braille blank, Mongolian free variation selectors, tag-variation selectors) removed,
then the control characters (all but \\n and \\t), then EVERY `<` escaped as `&lt;`, so no tag of any kind can exist in hardened text
(the `<untrusted` / `<owner` / `<gateway-note` escaping that follows is then a second line of defence). The escaping comes LAST, so nothing
removed or converted earlier can rebuild a tag afterwards. Text the bridge builds itself (the fixed wrapper line, the untrusted block
markers, `<redacted:kind>`, `<home>`, `<email>`, `<user>`, `<account>`) is added AFTER hardening and is never passed through it again.
Pure text in, text out. harden is idempotent on its own output: `&lt;` stays `&lt;`."""
import re
import unicodedata

from bridge import untrusted
from bridge.mailbox import tame

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")      # everything except \n (0x0a) and \t (0x09)
_FILLERS = frozenset("ᅟᅠㅤﾠ⠀͏")
_STRIP_CATEGORIES = ("Cf", "Mn", "Me")


def _dropped(c):
    o = ord(c)
    return (c in _FILLERS or 0x180B <= o <= 0x180F or 0xFE00 <= o <= 0xFE0F or 0xE0100 <= o <= 0xE01EF or o == 0xAD
            or unicodedata.category(c) in _STRIP_CATEGORIES)


FULLWIDTH_AT = "＠"


def fold_invisible(text):
    """NFKC, then invisible characters (Cf, combining marks, fillers) and control characters out: the first two steps of `harden`, WITHOUT
    the `<` escaping and the tag neutralising, so a later step (secret withholding, then `quote`/`harden`) sees the real characters and
    nothing is escaped twice."""
    t = unicodedata.normalize("NFKC", str(text if text is not None else ""))
    t = "".join(c for c in t if not _dropped(c))
    return _CONTROL.sub("", t)


def no_mentions(text):
    """Every `@` becomes the fullwidth U+FF20, so no `@file` mention in a message that goes to a session can be expanded. Call it LAST:
    NFKC (inside harden / fold_invisible) turns U+FF20 back into `@`."""
    return str(text).replace("@", FULLWIDTH_AT)


def harden(text):
    t = unicodedata.normalize("NFKC", str(text if text is not None else ""))
    t = "".join(c for c in t if not _dropped(c))
    t = _CONTROL.sub("", t)
    t = t.replace("<", "&lt;")
    return tame(untrusted.neutralise(t))
