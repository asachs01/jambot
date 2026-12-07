"""Helpers for cleaning and comparing song titles from setlists.

Jam leaders write keys in a few different ways:

    1. Dark Hollow (C)
    2. Dark Hollow – C
    3. Lonesome Road Blues– G

The key is not part of the song's name, so it must never leak into the Spotify
search query or the stored-version lookup (otherwise the same song stored in G
never matches the song when it is called in A).
"""
import re
import unicodedata
from typing import Optional

# " – G", "– Am", " - F#", " — Bb" at the end of a title. Uppercase note letter
# only, so titles that happen to end in "... - a" or "... - the" are untouched.
_DASH_KEY_SUFFIX = re.compile(
    r"\s*[\-\u2010\u2011\u2012\u2013\u2014\u2212]\s*"
    r"[A-G][#b\u266f\u266d]?(?:maj|min|m|M)?\d?\s*$"
)
_TRAILING_PAREN = re.compile(r"\s*\([^)]*\)\s*$")

_QUOTES = {
    "\u2018": "'", "\u2019": "'", "\u02bc": "'", "`": "'",
    "\u201c": '"', "\u201d": '"',
}


def strip_key_suffix(title: str) -> str:
    """Remove trailing key annotations like ``(G)``, `` – G`` or ``(A) (faster)``."""
    if not title:
        return ""
    cleaned = title.strip()
    # Repeat until stable so "Song – A (slow)" and "Song (A) (faster)" both clean up.
    while True:
        updated = _TRAILING_PAREN.sub("", cleaned).strip()
        updated = _DASH_KEY_SUFFIX.sub("", updated).strip()
        if updated == cleaned:
            return cleaned
        cleaned = updated


def normalize_title(title: str) -> str:
    """Lowercase, key-free, punctuation-light form used to compare titles."""
    if not title:
        return ""
    text = strip_key_suffix(title)
    for src, dst in _QUOTES.items():
        text = text.replace(src, dst)
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9']+", " ", text)
    text = text.replace("'", "")
    text = re.sub(r"\s+", " ", text).strip()
    if text.startswith("the "):
        text = text[4:]
    return text


def titles_match(a: Optional[str], b: Optional[str]) -> bool:
    """True if two titles are the same song after normalisation."""
    na, nb = normalize_title(a or ""), normalize_title(b or "")
    return bool(na) and na == nb
