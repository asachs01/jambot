"""Regression: setlists that write keys as 'Title \u2013 G' must not put the key in the title."""
from src.setlist_parser import SetlistParser

DASH_KEY_SETLIST = (
    "Here\u2019s the upcoming setlist for the 6:30 jam on 12/08/26. If you want to sing any of these, "
    "please let me know.\n\n"
    "1. Lonesome Road Blues\u2013 G\n"
    "2. Are You Missing Me \u2013 G\n"
    "3. Little Georgia Rose \u2013 A\n"
    "4. Bury Me Beneath the Willow \u2013 A\n"
    "5. Dark Hollow \u2013 C\n"
    "6. Blue Night \u2013 B\n"
    "7. Man of Constant Sorrow \u2013 G\n"
    "8. Farther Along \u2013 G\n"
)


def test_dash_keys_are_stripped_from_titles():
    parsed = SetlistParser().parse_setlist(DASH_KEY_SETLIST)
    assert parsed is not None
    assert [s['title'] for s in parsed['songs']] == [
        "Lonesome Road Blues", "Are You Missing Me", "Little Georgia Rose",
        "Bury Me Beneath the Willow", "Dark Hollow", "Blue Night",
        "Man of Constant Sorrow", "Farther Along",
    ]
    assert [s['key'] for s in parsed['songs']] == [
        "G", "G", "A", "A", "C", "B", "G", "G",
    ]


def test_parenthetical_keys_still_work():
    parsed = SetlistParser().parse_setlist(
        "Here's the setlist for the 7pm jam on January 15, 2024.\n\n1. Dark Hollow (C) (faster)\n2. Rocky Top (A)\n"
    )
    assert [s['title'] for s in parsed['songs']] == ["Dark Hollow", "Rocky Top"]
    assert [s['key'] for s in parsed['songs']] == ["C", "A"]
