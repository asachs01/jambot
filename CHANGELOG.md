# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed
- Dependency maintenance consolidation: Discord.py 2.7.1, spotipy 2.26.0, redis 8.2.0, fakeredis 2.41.0; raised floors for httpx (>=0.29.0), jinja2 (>=3.1.6), and anthropic (>=2.17.0).
- Docs site: Astro 7.4.14 and transitive lockfile bumps (h3, defu, nanoid).
- GitHub Actions: checkout/setup-python/setup-node v7, upload-pages-artifact/deploy-pages v5.

### Added
- **Playing This Week songbook links** (off by default). When `JAMBOT_SONGBOOK_BASE_URL` is set, playlist announcements in Discord include a pre-encoded link to a static songbook (`#/this-week?d=&s=&p=`) carrying that week's songs, keys, date, and Spotify playlist URL — no callback to Jambot. Parsed setlist keys (`Title (G)`, `Title — G`, etc.) are preserved alongside cleaned titles for the link while Spotify search and stored-version matching remain key-free.
- **Automatic song picking** (off by default). For songs with no stored version, an LLM judge (via OpenRouter) chooses among Spotify candidates, weighing title/artist match, original vs live/karaoke/tribute, the jam's past approved picks, duration and popularity. Confident picks are saved as the preferred version (marked `auto`) and the playlist posts with no human step; unsure songs go to the normal approval DM with the judge's ranking and reasoning. Modes `off` / `shadow` / `auto` and a confidence threshold are configurable per server with `/jambot-autopick` or via `JAMBOT_AUTO_PICK_*` env vars. See CONFIGURATION.md.
- `/jambot-song-override` lets an approver replace the remembered version of any song (including an auto pick); it also swaps the track in the latest playlist.
- `song_pick_decisions` table logs every judge decision and what was finally chosen; `scripts/eval_song_picker.py` scores the judge against past admin approvals.
- Spotify search now gathers a wider candidate pool (duration, popularity, release date) for the judge.

### Fixed
- Setlists that write keys as `Song – G` (dash instead of parentheses) put the key in the song title, so Spotify searches were noisy and stored versions could not match when a song was called in a different key. Keys are now stripped and stored-version lookup ignores case, punctuation, curly quotes, a leading "The", and key suffixes.

### Changed
- **BREAKING**: Chord chart PDF generation, transposition, and rendering now use Premium API instead of local code
- Manual chart creation via modal now uses Premium API for PDF rendering
- Chart view command now uses Premium API for PDF rendering and transposition
- Transpose command now uses Premium API for both transposition and PDF rendering
- Mention handler now uses Premium API for chart lookup, transposition, and PDF rendering
- Added graceful degradation when Premium API is unavailable (charts saved but PDF preview may be unavailable)

### Added
- New `render_pdf()` method in PremiumClient for rendering chart data to PDF
- New `transpose_chart()` method in PremiumClient for transposing charts
- New `create_manual_chart()` method in PremiumClient for manual chart creation
- New `TransposedChart` dataclass for transposition results
- Local helper functions for parsing modal input and converting database format to API format
- Chord chart generation feature with `/jambot-chart` slash command (create, view, list, transpose).
- PDF chord charts in TNBGJ songbook format (landscape letter, lyrics left, chord grid right).
- Chromatic transposition utility with bluegrass-appropriate sharp/flat spellings.
- Mention-based chord chart requests (`@jambot chord chart for Mountain Dew in G`).
- `chord_charts` PostgreSQL table for storing chord progressions per guild.
- Health check now monitors Discord connection status - returns 503 when disconnected to trigger automatic restart
- `/jambot-feedback` command for users to submit bug reports, feature requests, and general feedback
- Feedback notifications sent to maintainer via DM (configure with `FEEDBACK_NOTIFY_USER_ID`)
- Post-playlist satisfaction ratings with thumbs up/down reactions
- Usage analytics tracking for playlists created, commands used, and feedback submitted
- New database tables: `feedback` for user feedback, `usage_stats` for aggregated analytics
- `/jambot-retry` command to retry playlist creation after fixing missing song selections
- `/jambot-workflow-status` command to view active approval workflows and their progress
- `/jambot-cancel-workflow` command to explicitly cancel an active workflow
- Workflow expiration: workflows automatically expire after 48 hours and are cleaned up every 6 hours
- Improved error messages for missing song selections with workflow ID and clear instructions
- Astro Starlight documentation site at jambot.app with bluegrass branding
- GitHub Actions workflow for automatic documentation deployment

### Fixed
- Health check stayed stuck at 503 indefinitely after the first WebSocket reconnect. discord.py fires `on_resumed` (not `on_connect`) when resuming a session, so health state was never re-marked as connected. Added `on_resumed` handler and a defensive `set_connected()` in `on_ready`.
- Fix setlist detection failing when jam leader adds parenthetical comments between "setlist" and "for" (e.g., "Here's the setlist (as requested by Kristy) for the 6:30 jam...")
- Setlist intro pattern now matches both "setlist" and "set list" (two words). Previously, jam leaders writing "set list" had their messages silently ignored despite the bot logging the detection attempt.
- Added near-miss breadcrumb logging in `is_setlist_message()`: when the intro pattern fails on a message that contains a setlist keyword or numbered list, log which signals (keyword/time/date/numbered_list) were present at INFO level so future pattern drift surfaces immediately instead of silently failing.
- Fix crash when creating playlist with missing selections when DISCORD_ADMIN_ID env var is not set. Now uses database approvers instead.
- Improve error message for missing song selections to explain how to retry after selecting songs.
- Switch to raw reaction events for more reliable DM reaction handling.
- Fix workflow cleanup bug: workflows now remain active when missing songs detected, allowing users to fix and retry with checkmark
- Fix manual song submissions: songs submitted via DM reply or emoji reaction are now persisted to database immediately
- Persist active approval workflows to database so they survive bot restarts
- Fix Spotify API errors in headless environments by using access token directly instead of auth_manager
- Fix selection key mismatch: use string keys consistently for JSONB compatibility (fixes "missing songs" false positives after restart)

## [1.0.0] - 2025-12-16

### Added
- Support building DATABASE_URL from PG* environment variables
- /jambot-status command to view current configuration
- /jambot-process command for manual setlist processing
- Multi-guild Spotify authentication support
- PostgreSQL database support

### Changed
- Migrated database from SQLite to PostgreSQL

### Fixed
- Check spotify_tokens table for authorization status
- Ensure manual process command sender receives DM workflow
- Allow admins to use /jambot-process, improve error message
- Allow notes after song key in setlist parser
