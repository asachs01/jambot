"""Helpers for cleaning and comparing song titles from setlists.

Jam leaders write keys in a few different ways:

    1. Dark Hollow (C)
    2. Dark Hollow – C
    3. Lonesome Road Blues– G

The key is not part of the song's name, so it must never leak into the Spotify
search query or the stored-version lookup (otherwise the same song stored in G
never matches the song when it is called in A). Keys are still useful for
downstream features (e.g. songbook "Playing This Week" links), so
``split_title_and_key`` preserves them separately.
"""
import re
import unicodedata
from typing import Optional, Tuple

# " – G", "– Am", " - F#", " — Bb" at the end of a title. Uppercase note letter
# only, so titles that happen to end in "... - a" or "... - the" are untouched.
_DASH_KEY_SUFFIX = re.compile(
    r"\s*[\-\u2010\u2011\u2012\u2013\u2014\u2212]\s*"
    r"([A-G][#b\u266f\u266d]?(?:maj|min|m|M)?\d?)\s*$"
)
_TRAILING_PAREN = re.compile(r"\s*\(([^)]*)\)\s*$")
# Musical key inside parentheses (allows lowercase note letters from setlists).
_KEY_TOKEN = re.compile(
    r"^[A-Ga-g][#b\u266f\u266d]?(?:maj|min|m|M)?\d?$"
)

_QUOTES = {
    "\u2018": "'", "\u2019": "'", "\u02bc": "'", "`": "'",
    "\u201c": '"', "\u201d": '"',
}


def looks_like_key(token: Optional[str]) -> bool:
    """True if ``token`` looks like a musical key (e.g. G, Am, F#)."""
    if not token:
        return False
    return bool(_KEY_TOKEN.match(token.strip()))


def split_title_and_key(title: str) -> Tuple[str, Optional[str]]:
    """Split a raw setlist title into ``(clean_title, optional_key)``.

    Mirrors ``strip_key_suffix`` cleanup while capturing the first musical key
    found among trailing annotations like ``(G)``, `` – Am``, or ``(A) (faster)``.
    Non-key parentheticals (tempo notes, etc.) are discarded from the title.
    """
    if not title:
        return "", None
    cleaned = title.strip()
    found_key: Optional[str] = None
    # Repeat until stable so "Song – A (slow)" and "Song (A) (faster)" both clean up.
    while True:
        paren = _TRAILING_PAREN.search(cleaned)
        if paren:
            inner = paren.group(1).strip()
            if found_key is None and looks_like_key(inner):
                found_key = inner
            cleaned = cleaned[: paren.start()].rstrip()
            continue
        dash = _DASH_KEY_SUFFIX.search(cleaned)
        if dash:
            if found_key is None:
                found_key = dash.group(1)
            cleaned = cleaned[: dash.start()].rstrip()
            continue
        return cleaned, found_key


def strip_key_suffix(title: str) -> str:
    """Remove trailing key annotations like ``(G)``, `` – G`` or ``(A) (faster)``."""
    return split_title_and_key(title)[0]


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
