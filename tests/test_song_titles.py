"""Tests for song title cleaning and normalisation."""
import pytest

from src.song_titles import normalize_title, strip_key_suffix, titles_match


@pytest.mark.parametrize("raw,clean", [
    ("Lonesome Road Blues\u2013 G", "Lonesome Road Blues"),   # en dash, no space (seen in production)
    ("Are You Missing Me \u2013 G", "Are You Missing Me"),
    ("Dark Hollow \u2013 C", "Dark Hollow"),
    ("Blue Night \u2013 B", "Blue Night"),
    ("Rank Stranger - Am", "Rank Stranger"),
    ("Mountain Dew \u2014 F#m", "Mountain Dew"),
    ("Sally Goodin \u2013 A (slow)", "Sally Goodin"),
    ("Dark Hollow (C) (faster)", "Dark Hollow"),
    ("Dark Hollow (C)", "Dark Hollow"),
    ("Will the Circle Be Unbroken", "Will the Circle Be Unbroken"),
    ("Bury Me Beneath the Willow", "Bury Me Beneath the Willow"),
    ("  Farther Along \u2013 G  ", "Farther Along"),
    ("", ""),
])
def test_strip_key_suffix(raw, clean):
    assert strip_key_suffix(raw) == clean


def test_lowercase_dash_word_is_not_a_key():
    assert strip_key_suffix("Take Me Home - a") == "Take Me Home - a"
    assert strip_key_suffix("Rock Salt and Nails - Live") == "Rock Salt and Nails - Live"


def test_normalize_ignores_case_punctuation_quotes_and_leading_the():
    assert normalize_title("I\u2019ll Fly Away") == normalize_title("ill fly away")
    assert normalize_title("The Angel Band") == normalize_title("angel band")
    assert normalize_title("Rock & Roll") == normalize_title("rock and roll")
    assert normalize_title("Dark Hollow \u2013 C") == normalize_title("dark hollow")


def test_titles_match():
    assert titles_match("Man of Constant Sorrow \u2013 G", "Man of Constant Sorrow (D)")
    assert not titles_match("Dark Hollow", "Blue Night")
    assert not titles_match("", "")
