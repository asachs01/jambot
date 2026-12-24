"""Tests for Playing This Week songbook URL and Discord announcement helpers."""
from urllib.parse import parse_qs, urlsplit

from src.songbook import (
    build_playlist_announcement_message,
    build_songbook_this_week_url,
    format_songbook_line,
)


BASE = "https://songbook.peterconnolly.co"
SONGS = [
    {"number": 1, "title": "Dark Hollow", "key": "C"},
    {"number": 2, "title": "Rocky Top", "key": "A"},
    {"number": 3, "title": "Amazing Grace", "key": None},
]
PLAYLIST = "https://open.spotify.com/playlist/abc123"


def _fragment_query(url: str) -> dict:
    """Parse query params from a hash-routed URL (`.../#/path?a=1&b=2`)."""
    # urlsplit puts `#/this-week?d=...` entirely in fragment.
    fragment = urlsplit(url).fragment
    assert "?" in fragment
    _, query = fragment.split("?", 1)
    return parse_qs(query, keep_blank_values=True)


class TestFormatSongbookLine:
    def test_title_with_key_uses_em_dash(self):
        assert format_songbook_line("Dark Hollow", "C") == "Dark Hollow \u2014 C"

    def test_title_without_key(self):
        assert format_songbook_line("Amazing Grace") == "Amazing Grace"
        assert format_songbook_line("Amazing Grace", None) == "Amazing Grace"
        assert format_songbook_line("Amazing Grace", "") == "Amazing Grace"
        assert format_songbook_line("Amazing Grace", "  ") == "Amazing Grace"


class TestBuildSongbookThisWeekUrl:
    def test_returns_none_when_base_url_unset(self, monkeypatch):
        # Explicit empty/whitespace disables regardless of Config.
        assert build_songbook_this_week_url(
            songs=SONGS, date="1/15/24", playlist_url=PLAYLIST, base_url=""
        ) is None
        assert build_songbook_this_week_url(
            songs=SONGS, date="1/15/24", playlist_url=PLAYLIST, base_url="   "
        ) is None
        # Config unset + base_url omitted → disabled.
        monkeypatch.setattr("src.songbook.Config.SONGBOOK_BASE_URL", None)
        assert build_songbook_this_week_url(
            songs=SONGS, date="1/15/24", playlist_url=PLAYLIST
        ) is None

    def test_strips_trailing_slash_on_base(self):
        url = build_songbook_this_week_url(
            songs=SONGS[:1], date="1/15/24", base_url=BASE + "/"
        )
        assert url.startswith(f"{BASE}/#/this-week?")

    def test_full_url_encodes_songs_date_and_playlist(self):
        url = build_songbook_this_week_url(
            songs=SONGS,
            date="January 15, 2024",
            playlist_url=PLAYLIST,
            base_url=BASE,
        )
        assert url.startswith(f"{BASE}/#/this-week?")
        params = _fragment_query(url)
        assert params["d"] == ["January 15, 2024"]
        assert params["p"] == [PLAYLIST]
        songs_param = params["s"][0]
        assert songs_param == (
            "Dark Hollow \u2014 C\n"
            "Rocky Top \u2014 A\n"
            "Amazing Grace"
        )

    def test_omits_empty_date_and_playlist(self):
        url = build_songbook_this_week_url(
            songs=SONGS[:1], date="", playlist_url=None, base_url=BASE
        )
        params = _fragment_query(url)
        assert "d" not in params
        assert "p" not in params
        assert "s" in params

    def test_encodes_special_characters(self):
        songs = [
            {"title": "I'll Fly Away", "key": "G"},
            {"title": "Song & Dance", "key": "F#m"},
            {"title": "100% Bluegrass", "key": None},
        ]
        url = build_songbook_this_week_url(
            songs=songs,
            date="3/1/24",
            playlist_url="https://open.spotify.com/playlist/x?si=1&utm=test",
            base_url=BASE,
        )
        # Spaces as %20 (quote, not quote_plus).
        query = urlsplit(url).fragment.split("?", 1)[1]
        assert "%20" in query
        assert "I'll" not in query  # apostrophe path is encoded or preserved via params
        params = _fragment_query(url)
        lines = params["s"][0].split("\n")
        assert lines[0] == "I'll Fly Away \u2014 G"
        assert lines[1] == "Song & Dance \u2014 F#m"
        assert lines[2] == "100% Bluegrass"
        assert params["p"][0] == "https://open.spotify.com/playlist/x?si=1&utm=test"

    def test_skips_blank_titles(self):
        url = build_songbook_this_week_url(
            songs=[{"title": ""}, {"title": "  "}, {"title": "Keep Me", "key": "G"}],
            base_url=BASE,
        )
        params = _fragment_query(url)
        assert params["s"] == ["Keep Me \u2014 G"]

    def test_uses_config_when_base_url_not_passed(self, monkeypatch):
        monkeypatch.setattr("src.songbook.Config.SONGBOOK_BASE_URL", BASE)
        url = build_songbook_this_week_url(songs=SONGS[:1], date="1/15")
        assert url is not None
        assert url.startswith(f"{BASE}/#/this-week?")

        monkeypatch.setattr("src.songbook.Config.SONGBOOK_BASE_URL", None)
        assert build_songbook_this_week_url(songs=SONGS[:1], date="1/15") is None


class TestPlaylistAnnouncementMessage:
    def test_unchanged_when_songbook_disabled(self):
        message = build_playlist_announcement_message(
            playlist_name="Bluegrass Jam January 15, 2024",
            playlist_url=PLAYLIST,
            song_count=3,
            songs=SONGS,
            date="January 15, 2024",
            base_url="",
        )
        assert message == (
            "🎵 **Playlist created!**\n"
            "**Bluegrass Jam January 15, 2024**\n"
            f"{PLAYLIST}\n"
            "(3 songs)\n"
            "\n_React with 👍 or 👎 to rate this playlist!_"
        )
        assert "Songbook" not in message
        assert "this-week" not in message

    def test_includes_songbook_link_when_enabled(self):
        message = build_playlist_announcement_message(
            playlist_name="Bluegrass Jam January 15, 2024",
            playlist_url=PLAYLIST,
            song_count=3,
            songs=SONGS,
            date="January 15, 2024",
            base_url=BASE,
        )
        assert "🎵 **Playlist created!**" in message
        assert PLAYLIST in message
        assert "[Songbook / Playing This Week](" in message
        assert f"{BASE}/#/this-week?" in message
        # Link sits before the satisfaction footer.
        link_idx = message.index("Songbook / Playing This Week")
        footer_idx = message.index("_React with")
        assert link_idx < footer_idx

        # Extract URL from the Songbook markdown link and verify encoding.
        marker = "[Songbook / Playing This Week]("
        start = message.index(marker) + len(marker)
        end = message.index(")", start)
        url = message[start:end]
        params = _fragment_query(url)
        assert "Dark Hollow \u2014 C" in params["s"][0]
        assert params["p"] == [PLAYLIST]
