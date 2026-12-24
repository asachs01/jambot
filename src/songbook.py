"""Pre-encoded 'Playing This Week' songbook URL helpers.

When ``JAMBOT_SONGBOOK_BASE_URL`` is set, playlist announcements can include a
link to a static songbook (e.g. https://songbook.peterconnolly.co/) that carries
this week's songs, keys, date, and Spotify playlist URL entirely in the hash
query string — no callback to Jambot required.
"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence
from urllib.parse import quote, urlencode

from src.config import Config

# Em dash between title and key, matching the songbook's expected line format.
_TITLE_KEY_SEP = " \u2014 "  # " — "


def format_songbook_line(title: str, key: Optional[str] = None) -> str:
    """Format one song line for the songbook ``s`` parameter.

    Returns ``Title — Key`` when a key is present, otherwise just ``Title``.
    """
    clean_title = (title or "").strip()
    clean_key = (key or "").strip() if key else ""
    if clean_key:
        return f"{clean_title}{_TITLE_KEY_SEP}{clean_key}"
    return clean_title


def build_songbook_this_week_url(
    *,
    songs: Sequence[Mapping[str, Any]],
    date: Optional[str] = None,
    playlist_url: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Optional[str]:
    """Build a ``#/this-week`` songbook URL, or ``None`` when disabled.

    Args:
        songs: Song dicts with at least ``title`` and optional ``key``.
        date: Setlist date string (``d`` query param). Omitted when empty.
        playlist_url: Spotify playlist URL (``p`` query param). Omitted when empty.
        base_url: Override for ``Config.SONGBOOK_BASE_URL``. Pass ``None`` to
            use config; empty string disables linking.

    Returns:
        Full URL like
        ``https://songbook.example/#/this-week?d=...&s=...&p=...``,
        or ``None`` if no base URL is configured.
    """
    if base_url is None:
        base = Config.SONGBOOK_BASE_URL or ""
    else:
        base = base_url
    base = base.strip().rstrip("/")
    if not base:
        return None

    lines = []
    for song in songs:
        title = (song.get("title") or "").strip()
        if not title:
            continue
        lines.append(format_songbook_line(title, song.get("key")))

    params = []
    date_value = (date or "").strip()
    if date_value:
        params.append(("d", date_value))
    if lines:
        # Newline-separated "Title — Key" (or bare Title) lines.
        params.append(("s", "\n".join(lines)))
    playlist_value = (playlist_url or "").strip()
    if playlist_value:
        params.append(("p", playlist_value))

    # quote (not quote_plus) so spaces are %20; fine inside a hash fragment.
    query = urlencode(params, quote_via=quote)
    if query:
        return f"{base}/#/this-week?{query}"
    return f"{base}/#/this-week"


def build_playlist_announcement_message(
    *,
    playlist_name: str,
    playlist_url: str,
    song_count: int,
    songs: Sequence[Mapping[str, Any]] = (),
    date: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Build the Discord channel message for a newly created playlist.

    When a songbook base URL is configured, appends a markdown link to the
    pre-encoded Playing This Week page. When unconfigured, the message matches
    the historical format exactly.
    """
    message = (
        f"🎵 **Playlist created!**\n"
        f"**{playlist_name}**\n"
        f"{playlist_url}\n"
        f"({song_count} songs)\n"
    )
    songbook_url = build_songbook_this_week_url(
        songs=songs,
        date=date,
        playlist_url=playlist_url,
        base_url=base_url,
    )
    if songbook_url:
        message += f"[Songbook / Playing This Week]({songbook_url})\n"
    message += "\n_React with 👍 or 👎 to rate this playlist!_"
    return message
