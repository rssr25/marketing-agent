"""Turning names into ids and tags: one slug for UTM tags, project files and template variables."""

from __future__ import annotations

import re
import unicodedata

# Latin letters that Unicode does not split into a base letter and an accent.
_LETTERS = str.maketrans(
    {"ß": "ss", "æ": "ae", "ø": "o", "œ": "oe", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "\u0131": "i"}
)
_NOT_KEY = re.compile(r"[^a-z0-9]+")


def fold(value: str) -> str:
    """Lowercase ASCII where the text allows it: "Türchen" becomes "turchen", "Straße" "strasse".
    Letters of other scripts drop out; the caller's fallback stands in when nothing is left."""
    decomposed = unicodedata.normalize("NFKD", value.lower().translate(_LETTERS))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def shorten(value: str, max_len: int, sep: str) -> str:
    """At most max_len characters, cut at a word boundary when one is in the second half."""
    if len(value) <= max_len:
        return value
    cut = value.rfind(sep, 0, max_len + 1)
    return (value[:cut] if cut > max_len // 2 else value[:max_len]).rstrip(sep)


def slug(
    value: str, *, sep: str = "-", max_len: int = 64, fallback: str = "item", letter_first: bool = False
) -> str:
    """Lowercase letters and digits joined by sep. With letter_first the result starts with a letter
    (fallback is put in front otherwise), as ids in config files and template variables need."""
    cleaned = _NOT_KEY.sub(sep, fold(value)).strip(sep)
    if letter_first and not cleaned[:1].isalpha():
        cleaned = f"{fallback}{sep}{cleaned}".strip(sep)
    return shorten(cleaned, max_len, sep) or fallback
