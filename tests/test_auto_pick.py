"""Tests for the auto-pick service, bot integration and override command."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from src.auto_pick import (
    AutoPickService, AutoPickSettings, all_songs_resolved, build_selections,
)
from src.song_picker import SongPicker


def track(i, name="Song", artist="Bill Monroe", album="Classics", **extra):
    return {"id": f"t{i}", "name": name, "artist": artist, "album": album,
            "url": f"https://open.spotify.com/track/t{i}", "uri": f"spotify:track:t{i}", **extra}


def picker_with(replies):
    """SongPicker answering by requested_song: replies maps title -> model JSON."""
    def handler(request):
        body = json.loads(request.content)
        title = json.loads(body["messages"][1]["content"])["requested_song"]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(replies[title])}}]})
    transport = httpx.MockTransport(handler)
    return SongPicker(api_key="k", model="m", timeout=5, client_factory=lambda: httpx.AsyncClient(transport=transport))


class FakeSpotify:
    def __init__(self, pools):
        self.pools = pools

    def search_candidates(self, title, limit=8, extra_queries=None):
        return list(self.pools.get(title, []))

    def search_song(self, title, limit=3):
        return list(self.pools.get(title, []))[:limit]


def fake_db():
    db = MagicMock()
    db.get_style_examples.return_value = []
    ids = iter(range(100, 200))
    db.record_pick_decision.side_effect = lambda **kw: next(ids)
    db.get_auto_pick_settings.return_value = {'mode': None, 'threshold': None}
    return db


def matches():
    return [
        {'number': 1, 'title': 'Dark Hollow', 'stored_version': None, 'spotify_results': []},
        {'number': 2, 'title': 'Blue Night', 'stored_version': None, 'spotify_results': []},
        {'number': 3, 'title': 'Rocky Top', 'spotify_results': [],
         'stored_version': track(9, "Rocky Top")},
    ]


POOLS = {
    'Dark Hollow': [track(1, "Dark Hollow"), track(2, "Dark Hollow", "Cover Band")],
    'Blue Night': [track(3, "Blue Night"), track(4, "Blue Night (Karaoke)", "Karaoke")],
}
REPLIES = {
    'Dark Hollow': {"pick": 1, "confidence": 0.95, "reason": "Monroe original."},
    'Blue Night': {"pick": 1, "confidence": 0.5, "reason": "Several similar versions."},
}


# ---------------------------------------------------------------- settings

class TestSettings:
    def test_defaults_to_off(self):
        s = AutoPickService(fake_db()).get_settings(1)
        assert s.mode == 'off' and s.mode_source == 'default'
        assert 0 < s.threshold <= 1

    def test_guild_override_wins(self):
        db = fake_db()
        db.get_auto_pick_settings.return_value = {'mode': 'auto', 'threshold': 0.9}
        s = AutoPickService(db).get_settings(1)
        assert (s.mode, s.threshold, s.mode_source, s.threshold_source) == ('auto', 0.9, 'guild', 'guild')

    def test_invalid_values_fall_back(self):
        db = fake_db()
        db.get_auto_pick_settings.return_value = {'mode': 'bogus', 'threshold': 5}
        s = AutoPickService(db).get_settings(1)
        assert s.mode == 'off' and s.threshold == 1.0

    def test_db_failure_means_off(self):
        db = fake_db()
        db.get_auto_pick_settings.side_effect = RuntimeError("db down")
        assert AutoPickService(db).get_settings(1).mode == 'off'


# ------------------------------------------------------------------- apply

class TestApply:
    async def test_auto_mode_splits_confident_and_unsure(self):
        db, ms = fake_db(), matches()
        svc = AutoPickService(db, picker_with(REPLIES))
        report = await svc.apply(1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.85))

        assert [x['title'] for x in report.auto_approved] == ['Dark Hollow']
        assert [x['title'] for x in report.needs_review] == ['Blue Night']
        assert report.stored == ['Rocky Top']
        assert not report.all_resolved

        assert ms[0]['auto_pick']['id'] == 't1' and ms[0]['auto_pick']['confidence'] == 0.95
        assert 'auto_pick' not in ms[1] and ms[1]['suggestion']['id'] == 't3'
        assert len(ms[1]['spotify_results']) == 2          # options for the admin DM
        assert ms[0]['decision_id'] == 100 and ms[1]['decision_id'] == 101
        assert 'decision_id' not in ms[2]                   # stored songs are not judged

    async def test_all_resolved_when_everything_confident(self):
        ms = matches()[:1] + [matches()[2]]
        report = await AutoPickService(fake_db(), picker_with(REPLIES)).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.85))
        assert report.all_resolved and all_songs_resolved(ms)

    async def test_stricter_threshold_sends_more_to_review(self):
        ms = matches()
        await AutoPickService(fake_db(), picker_with(REPLIES)).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.99))
        assert not any(m.get('auto_pick') for m in ms)

    async def test_shadow_mode_logs_but_changes_nothing_for_admins(self):
        db, ms = fake_db(), matches()
        report = await AutoPickService(db, picker_with(REPLIES)).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('shadow', 0.85))
        assert not any(m.get('auto_pick') or m.get('suggestion') for m in ms)
        assert [m['spotify_results'] for m in ms[:2]] == [POOLS['Dark Hollow'][:3], POOLS['Blue Night'][:3]]
        assert db.record_pick_decision.call_count == 2
        assert not all_songs_resolved(ms)
        assert report.auto_approved == []

    async def test_no_candidates_needs_review(self):
        ms = [{'number': 1, 'title': 'Obscure Song', 'stored_version': None, 'spotify_results': []}]
        report = await AutoPickService(fake_db(), picker_with({})).apply(
            1, ms, FakeSpotify({}), AutoPickSettings('auto', 0.85))
        assert report.needs_review and ms[0]['spotify_results'] == []

    async def test_judge_rejection_is_flagged_for_the_dm(self):
        replies = {'Dark Hollow': {"pick": None, "confidence": 0.1, "reason": "Wrong songs."}}
        ms = matches()[:1]
        await AutoPickService(fake_db(), picker_with(replies)).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.85))
        assert ms[0]['judge_rejected'] and not ms[0].get('auto_pick')
        assert len(ms[0]['spotify_results']) == 2

    async def test_llm_outage_falls_back_to_classic_options(self):
        picker = SongPicker(api_key="", model="m")
        ms = matches()[:1]
        report = await AutoPickService(fake_db(), picker).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.85))
        assert report.needs_review and not ms[0].get('auto_pick')
        assert [t['id'] for t in ms[0]['spotify_results']] == ['t1', 't2']

    async def test_decision_logging_failure_does_not_break_flow(self):
        db, ms = fake_db(), matches()[:1]
        db.record_pick_decision.side_effect = RuntimeError("db write failed")
        report = await AutoPickService(db, picker_with(REPLIES)).apply(
            1, ms, FakeSpotify(POOLS), AutoPickSettings('auto', 0.85))
        assert ms[0]['auto_pick'] and ms[0]['decision_id'] is None
        assert report.auto_approved


def test_build_selections_marks_auto_picks_and_keeps_stored_versions():
    ms = [
        {'number': 1, 'title': 'A', 'stored_version': track(9), 'spotify_results': []},
        {'number': 2, 'title': 'B', 'stored_version': None, 'spotify_results': [],
         'auto_pick': {**track(1), 'confidence': 0.93, 'reason': 'good'}},
    ]
    sel = build_selections(ms)
    assert set(sel) == {'1', '2'}
    assert sel['2']['selection_source'] == 'auto' and sel['2']['auto_confidence'] == 0.93
    assert 'selection_source' not in sel['1']


# ------------------------------------------------------------- bot flow

SETLIST = {'date': '12/08/26', 'time': '6:30', 'songs': [
    {'number': 1, 'title': 'Dark Hollow \u2013 C'}, {'number': 2, 'title': 'Blue Night \u2013 B'}]}


def make_bot(db, settings, apply_result):
    from src.bot import JamBot
    with patch('src.bot.Database', return_value=db), patch('src.bot.JambotCommands'), \
            patch('src.bot.ChartCommands'), patch.object(JamBot, 'cleanup_expired_workflows') as t:
        t.start = MagicMock()
        bot = JamBot()
    bot.auto_pick = MagicMock()
    bot.auto_pick.get_settings.return_value = settings
    if isinstance(apply_result, Exception) or callable(apply_result):
        bot.auto_pick.apply = AsyncMock(side_effect=apply_result)
    else:
        bot.auto_pick.apply = AsyncMock(return_value=apply_result)
    bot._default_parser = MagicMock()
    bot._default_parser.parse_setlist.return_value = SETLIST
    bot.get_parser_for_guild = MagicMock(return_value=bot._default_parser)
    bot.create_playlist_from_workflow = AsyncMock()
    bot.send_approval_workflow = AsyncMock()
    bot.notify_admin = AsyncMock()
    return bot


def discord_message():
    m = MagicMock()
    m.guild.id = 42
    m.channel.id = 7
    m.content = "setlist"
    return m


class TestBotFlow:
    @patch('src.bot.SpotifyClient')
    async def test_auto_mode_posts_without_human_when_everything_resolved(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = None

        async def apply(guild_id, ms, spotify, settings):
            for m in ms:
                m['auto_pick'] = {**track(m['number']), 'confidence': 0.95, 'reason': 'good'}
            from src.auto_pick import AutoPickReport
            return AutoPickReport(auto_approved=[{'title': m['title']} for m in ms])

        bot = make_bot(db, AutoPickSettings('auto', 0.85), apply)
        await bot.handle_setlist_message(discord_message())

        bot.send_approval_workflow.assert_not_called()
        bot.create_playlist_from_workflow.assert_awaited_once()
        wf = bot.create_playlist_from_workflow.call_args[0][0]
        assert wf['auto_posted'] is True and wf['guild_id'] == 42
        assert set(wf['selections']) == {'1', '2'}
        assert all(s['selection_source'] == 'auto' for s in wf['selections'].values())
        # titles reach the DB lookup without the key suffix
        assert [c.args[1] for c in db.find_song.call_args_list] == ['Dark Hollow', 'Blue Night']

    @patch('src.bot.SpotifyClient')
    async def test_auto_mode_falls_back_to_admin_for_unsure_songs(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = None

        async def apply(guild_id, ms, spotify, settings):
            ms[0]['auto_pick'] = {**track(1), 'confidence': 0.95, 'reason': 'good'}
            from src.auto_pick import AutoPickReport
            return AutoPickReport(auto_approved=[{'title': 'Dark Hollow'}], needs_review=[{'title': 'Blue Night'}])

        bot = make_bot(db, AutoPickSettings('auto', 0.85), apply)
        await bot.handle_setlist_message(discord_message())

        bot.create_playlist_from_workflow.assert_not_called()
        bot.send_approval_workflow.assert_awaited_once()

    @patch('src.bot.SpotifyClient')
    async def test_off_mode_never_calls_judge_and_searches_spotify(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = None
        spotify_cls.return_value.search_song.return_value = [track(1)]
        bot = make_bot(db, AutoPickSettings('off', 0.85), None)
        await bot.handle_setlist_message(discord_message())

        bot.auto_pick.apply.assert_not_called()
        assert spotify_cls.return_value.search_song.call_count == 2
        bot.send_approval_workflow.assert_awaited_once()
        bot.create_playlist_from_workflow.assert_not_called()

    @patch('src.bot.SpotifyClient')
    async def test_judge_crash_falls_back_to_classic_flow(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = None
        spotify_cls.return_value.search_song.return_value = [track(1)]
        bot = make_bot(db, AutoPickSettings('auto', 0.85), RuntimeError("boom"))
        await bot.handle_setlist_message(discord_message())

        bot.create_playlist_from_workflow.assert_not_called()
        bot.send_approval_workflow.assert_awaited_once()
        sent = bot.send_approval_workflow.call_args.kwargs['song_matches']
        assert all(m['spotify_results'] for m in sent)  # admins still get Spotify options

    @patch('src.bot.SpotifyClient')
    async def test_stored_versions_alone_post_in_auto_mode(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = {
            'spotify_track_id': 't9', 'spotify_track_name': 'X', 'artist': 'A', 'album': 'B',
            'spotify_url': 'u', 'selection_source': 'admin'}
        from src.auto_pick import AutoPickReport
        bot = make_bot(db, AutoPickSettings('auto', 0.85), AutoPickReport(stored=['Dark Hollow', 'Blue Night']))
        await bot.handle_setlist_message(discord_message())
        bot.create_playlist_from_workflow.assert_awaited_once()

    @patch('src.bot.SpotifyClient')
    async def test_shadow_mode_never_auto_posts(self, spotify_cls):
        db = fake_db()
        db.find_song.return_value = None
        from src.auto_pick import AutoPickReport
        bot = make_bot(db, AutoPickSettings('shadow', 0.85), AutoPickReport())
        await bot.handle_setlist_message(discord_message())
        bot.create_playlist_from_workflow.assert_not_called()
        bot.send_approval_workflow.assert_awaited_once()


class TestNoApiKey:
    @patch('src.bot.SpotifyClient')
    async def test_shadow_and_auto_are_skipped_quietly_without_a_key(self, spotify_cls):
        for mode in ('shadow', 'auto'):
            db = fake_db()
            db.find_song.return_value = None
            spotify_cls.return_value.search_song.return_value = [track(1)]
            bot = make_bot(db, AutoPickSettings(mode, 0.85), None)
            bot.auto_pick.picker.available = False
            await bot.handle_setlist_message(discord_message())
            bot.auto_pick.apply.assert_not_called()
            bot.create_playlist_from_workflow.assert_not_called()
            bot.send_approval_workflow.assert_awaited_once()
            db.record_pick_decision.assert_not_called()


class TestPlaylistCreation:
    async def test_auto_picks_are_stored_as_auto_and_decisions_resolved(self):
        from src.bot import JamBot
        db = fake_db()
        db.add_or_update_song.return_value = 5
        db.create_setlist.return_value = 1
        with patch('src.bot.Database', return_value=db), patch('src.bot.JambotCommands'), \
                patch('src.bot.ChartCommands'), patch('src.bot.SpotifyClient') as sp, \
                patch.object(JamBot, 'cleanup_expired_workflows') as t:
            t.start = MagicMock()
            bot = JamBot()
            sp.return_value.create_playlist.return_value = {'id': 'pl', 'url': 'https://open.spotify.com/playlist/pl'}
            bot.get_channel = MagicMock()
            bot.get_channel.return_value.guild.id = 42
            bot.get_channel.return_value.send = AsyncMock()
            bot.notify_admin = AsyncMock()
            db.get_bot_configuration.return_value = None

            ms = [{'number': 1, 'title': 'Dark Hollow', 'stored_version': None, 'spotify_results': [track(1)],
                   'decision_id': 100, 'auto_pick': {**track(1), 'confidence': 0.95, 'reason': 'Monroe original.'}}]
            wf = {'setlist_data': {'date': '12/08/26', 'time': '6:30'}, 'song_matches': ms,
                  'original_channel_id': 7, 'guild_id': 42, 'message_ids': [], 'auto_posted': True,
                  'selections': build_selections(ms)}
            await bot.create_playlist_from_workflow(wf)

        kwargs = db.add_or_update_song.call_args.kwargs
        assert kwargs['selection_source'] == 'auto' and kwargs['auto_confidence'] == 0.95
        db.resolve_pick_decision.assert_called_once_with(100, 't1', 'auto')
        message = bot.notify_admin.call_args.args[0]
        assert 'Posted automatically' in message and 'Dark Hollow' in message and '/jambot-song-override' in message


# -------------------------------------------------------------- override

class TestOverride:
    async def test_override_updates_preference_decision_and_playlist(self):
        from src.autopick_commands import override_song
        db = fake_db()
        db.find_song.return_value = {'song_title': 'Dark Hollow', 'spotify_track_id': 'old'}
        db.add_or_update_song.return_value = 5
        db.get_latest_decision_for_song.return_value = {'id': 77}
        db.get_latest_playlist_containing_song.return_value = {
            'spotify_playlist_id': 'pl', 'playlist_name': 'Jam', 'spotify_playlist_url': 'https://x/pl'}
        spotify = MagicMock()
        spotify.get_track_from_url.return_value = track(2, "Dark Hollow", "Hazel Dickens")
        spotify.replace_track_in_playlist.return_value = True

        res = await override_song(db, spotify, 42, 'Dark Hollow \u2013 C', 'https://open.spotify.com/track/t2', user_id=1)

        assert res['ok']
        assert db.add_or_update_song.call_args.kwargs['selection_source'] == 'override'
        assert db.add_or_update_song.call_args.kwargs['song_title'] == 'Dark Hollow'
        db.resolve_pick_decision.assert_called_once_with(77, 't2', 'override')
        spotify.replace_track_in_playlist.assert_called_once_with('pl', 'old', spotify.get_track_from_url.return_value)
        assert 'Updated the playlist' in res['message']

    async def test_override_without_playlist_update(self):
        from src.autopick_commands import override_song
        db = fake_db()
        db.find_song.return_value = {'song_title': 'Dark Hollow', 'spotify_track_id': 'old'}
        db.add_or_update_song.return_value = 5
        spotify = MagicMock()
        spotify.get_track_from_url.return_value = track(2)
        res = await override_song(db, spotify, 42, 'Dark Hollow', 'u', update_playlist=False)
        assert res['ok'] and not spotify.replace_track_in_playlist.called

    async def test_override_same_track_is_noop(self):
        from src.autopick_commands import override_song
        db = fake_db()
        db.find_song.return_value = {'song_title': 'Dark Hollow', 'spotify_track_id': 't2'}
        spotify = MagicMock()
        spotify.get_track_from_url.return_value = track(2)
        res = await override_song(db, spotify, 42, 'Dark Hollow', 'u')
        assert res['unchanged'] and not db.add_or_update_song.called

    async def test_override_bad_link(self):
        from src.autopick_commands import override_song
        spotify = MagicMock()
        spotify.get_track_from_url.return_value = None
        res = await override_song(fake_db(), spotify, 42, 'Dark Hollow', 'nope')
        assert not res['ok']

    async def test_override_survives_playlist_failure(self):
        from src.autopick_commands import override_song
        db = fake_db()
        db.find_song.return_value = {'song_title': 'Dark Hollow', 'spotify_track_id': 'old'}
        db.add_or_update_song.return_value = 5
        db.get_latest_playlist_containing_song.return_value = {
            'spotify_playlist_id': 'pl', 'playlist_name': 'Jam', 'spotify_playlist_url': 'u'}
        spotify = MagicMock()
        spotify.get_track_from_url.return_value = track(2)
        spotify.replace_track_in_playlist.side_effect = RuntimeError("spotify 500")
        res = await override_song(db, spotify, 42, 'Dark Hollow', 'u')
        assert res['ok'] and "couldn't update the Spotify playlist" in res['message']
        assert db.add_or_update_song.called  # preference still saved
