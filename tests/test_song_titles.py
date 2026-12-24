"""Tests for song title cleaning and normalisation."""
import pytest

from src.song_titles import (
    looks_like_key,
    normalize_title,
    split_title_and_key,
    strip_key_suffix,
    titles_match,
)


@pytest.mark.parametrize("raw,clean,key", [
    ("Lonesome Road Blues\u2013 G", "Lonesome Road Blues", "G"),   # en dash, no space (seen in production)
    ("Are You Missing Me \u2013 G", "Are You Missing Me", "G"),
    ("Dark Hollow \u2013 C", "Dark Hollow", "C"),
    ("Blue Night \u2013 B", "Blue Night", "B"),
    ("Rank Stranger - Am", "Rank Stranger", "Am"),
    ("Mountain Dew \u2014 F#m", "Mountain Dew", "F#m"),
    ("Sally Goodin \u2013 A (slow)", "Sally Goodin", "A"),
    ("Dark Hollow (C) (faster)", "Dark Hollow", "C"),
    ("Dark Hollow (C)", "Dark Hollow", "C"),
    ("Will the Circle Be Unbroken", "Will the Circle Be Unbroken", None),
    ("Bury Me Beneath the Willow", "Bury Me Beneath the Willow", None),
    ("  Farther Along \u2013 G  ", "Farther Along", "G"),
    ("", "", None),
])
def test_strip_key_suffix(raw, clean, key):
    assert strip_key_suffix(raw) == clean
    assert split_title_and_key(raw) == (clean, key)


def test_lowercase_dash_word_is_not_a_key():
    assert strip_key_suffix("Take Me Home - a") == "Take Me Home - a"
    assert split_title_and_key("Take Me Home - a") == ("Take Me Home - a", None)
    assert strip_key_suffix("Rock Salt and Nails - Live") == "Rock Salt and Nails - Live"


def test_looks_like_key():
    assert looks_like_key("G")
    assert looks_like_key("Am")
    assert looks_like_key("F#")
    assert looks_like_key("Bb")
    assert not looks_like_key("faster")
    assert not looks_like_key("Live")
    assert not looks_like_key("")
    assert not looks_like_key(None)


def test_normalize_ignores_case_punctuation_quotes_and_leading_the():
    assert normalize_title("I\u2019ll Fly Away") == normalize_title("ill fly away")
    assert normalize_title("The Angel Band") == normalize_title("angel band")
    assert normalize_title("Rock & Roll") == normalize_title("rock and roll")
    assert normalize_title("Dark Hollow \u2013 C") == normalize_title("dark hollow")


def test_titles_match():
    assert titles_match("Man of Constant Sorrow \u2013 G", "Man of Constant Sorrow (D)")
    assert not titles_match("Dark Hollow", "Blue Night")
    assert not titles_match("", "")
