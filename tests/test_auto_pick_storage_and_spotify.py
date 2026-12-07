"""Tests for DB helpers, Spotify candidate search/playlist swap, review UI and eval harness."""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.song_picker import SongPicker
from src.song_picker_eval import evaluate


def track(i, name="Song", artist="Bill Monroe", album="Classics", **extra):
    return {"id": f"t{i}", "name": name, "artist": artist, "album": album,
            "url": f"https://open.spotify.com/track/t{i}", "uri": f"spotify:track:t{i}", **extra}


# ------------------------------------------------------------------ database

def make_db():
    from src.database import Database
    with patch.object(Database, '_initialize_schema'):
        return Database(database_url='postgresql://x:y@localhost/z')


class TestDatabaseHelpers:
    def test_find_song_uses_exact_match_first(self):
        db = make_db()
        row = {'song_title': 'Dark Hollow', 'spotify_track_id': 't1'}
        with patch.object(db, 'get_song_by_title', return_value=row) as exact:
            assert db.find_song(1, 'Dark Hollow') == row
            exact.assert_called_once_with(1, 'Dark Hollow')

    def test_find_song_normalised_match_ignores_key_suffix_case_and_quotes(self):
        db = make_db()
        stored = [
            {'song_title': 'Blue Night \u2013 B', 'spotify_track_id': 'a'},   # stored by an older release with the key in it
            {'song_title': "I\u2019ll Fly Away", 'spotify_track_id': 'b'},
        ]
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = stored
        with patch.object(db, 'get_song_by_title', return_value=None), \
                patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            assert db.find_song(1, 'Blue Night')['spotify_track_id'] == 'a'
            assert db.find_song(1, 'ill fly away \u2013 G')['spotify_track_id'] == 'b'
            assert db.find_song(1, 'Unknown Song') is None

    def test_add_or_update_song_passes_source_and_keeps_existing_on_same_track(self):
        db = make_db()
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = (5,)
        with patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            sid = db.add_or_update_song(1, 'Dark Hollow', 't1', 'Dark Hollow', 'Monroe', 'Classics', 'u',
                                        selection_source='auto', auto_confidence=0.93, auto_reason='good')
        assert sid == 5
        sql, params = conn.cursor.return_value.execute.call_args.args
        assert params[-3:] == ('auto', 0.93, 'good')
        # same-track reuse must not rewrite who chose the version
        assert "WHEN songs.spotify_track_id = EXCLUDED.spotify_track_id" in sql

    def test_add_or_update_song_is_backwards_compatible(self):
        db = make_db()
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = (1,)
        with patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            db.add_or_update_song(1, 'T', 'id', 'n', 'a', 'al', 'u')
        assert conn.cursor.return_value.execute.call_args.args[1][-3:] == ('admin', None, None)

    def test_style_examples_exclude_auto_picks(self):
        db = make_db()
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = []
        with patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            db.get_style_examples(1, 10)
        assert "<> 'auto'" in conn.cursor.return_value.execute.call_args.args[0]

    def test_record_and_resolve_decision(self):
        db = make_db()
        conn = MagicMock()
        conn.cursor.return_value.fetchone.return_value = (12,)
        with patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            did = db.record_pick_decision(1, 'Dark Hollow \u2013 C', 'auto', 'confident', model='m',
                                          pick_track_id='t1', confidence=0.9, reason='r', flags=['live'],
                                          candidates=[track(1, popularity=5)])
            assert did == 12
            params = conn.cursor.return_value.execute.call_args.args[1]
            assert params[2] == 'dark hollow'  # normalised for later lookups
            db.resolve_pick_decision(12, 't2', 'override')
            sql, p = conn.cursor.return_value.execute.call_args.args
            assert 'agreed' in sql and p[:2] == ('t2', 'override')

    def test_set_auto_pick_settings(self):
        db = make_db()
        conn = MagicMock()
        conn.cursor.return_value.rowcount = 1
        with patch.object(db, 'get_connection') as gc:
            gc.return_value.__enter__.return_value = conn
            assert db.set_auto_pick_settings(1, mode='auto', threshold=0.9) is True
            sql, p = conn.cursor.return_value.execute.call_args.args
            assert 'auto_pick_mode' in sql and p == ('auto', 0.9, 1)
            conn.cursor.return_value.rowcount = 0
            assert db.set_auto_pick_settings(1, mode='off') is False


# ------------------------------------------------------------------- spotify

def make_spotify():
    from src.spotify_client import SpotifyClient
    c = SpotifyClient.__new__(SpotifyClient)
    c.sp = MagicMock()
    c.guild_id = 1
    c.user_id = 'u'
    return c


def api_item(i, name):
    return {'id': f't{i}', 'name': name, 'uri': f'spotify:track:t{i}', 'duration_ms': 180000, 'popularity': 50,
            'artists': [{'name': 'Bill Monroe'}], 'external_urls': {'spotify': f'https://x/{i}'},
            'album': {'name': 'Classics', 'release_date': '1958-01-01', 'album_type': 'album'}}


class TestSpotify:
    def test_extract_track_info_adds_judge_signals_and_tolerates_missing_fields(self):
        c = make_spotify()
        full = c._extract_track_info([api_item(1, 'Dark Hollow')])[0]
        assert full['duration_ms'] == 180000 and full['popularity'] == 50 and full['release_date'] == '1958-01-01'
        slim = {'id': 'x', 'name': 'N', 'uri': 'u', 'artists': [], 'external_urls': {'spotify': 'l'}, 'album': None}
        out = c._extract_track_info([slim])[0]
        assert out['popularity'] is None and out['album'] == 'Unknown Album'

    def test_search_candidates_merges_dedupes_and_round_robins(self):
        c = make_spotify()
        responses = {
            'track:"Dark Hollow"': [api_item(1, 'Dark Hollow'), api_item(2, 'Dark Hollow (Live)')],
            'Dark Hollow': [api_item(1, 'Dark Hollow'), api_item(3, 'Dark Hollow'), api_item(4, 'Dark Hollow')],
        }
        c._direct_search = lambda query, limit=3: {'tracks': {'items': responses.get(query, [])}}
        out = c.search_candidates('Dark Hollow', limit=4)
        assert [t['id'] for t in out] == ['t1', 't2', 't3', 't4']

    def test_search_candidates_survives_a_failing_query(self):
        c = make_spotify()
        calls = []

        def search(query, limit=3):
            calls.append(query)
            if query.startswith('track:'):
                raise RuntimeError('boom')
            return {'tracks': {'items': [api_item(1, 'Dark Hollow')]}}
        c._direct_search = search
        assert [t['id'] for t in c.search_candidates('Dark Hollow')] == ['t1']

    def test_search_candidates_uses_extra_queries(self):
        c = make_spotify()
        seen = []
        c._direct_search = lambda query, limit=3: seen.append(query) or {'tracks': {'items': []}}
        c.search_candidates('Dark Hollow', extra_queries=['Dark Hollow Bill Monroe'])
        assert 'Dark Hollow Bill Monroe' in seen

    def test_replace_track_in_playlist_keeps_position(self):
        c = make_spotify()
        c._retry_api_call = lambda f, *a, **k: f(*a, **k)
        c.sp.playlist_items.return_value = {'items': [{'track': {'id': 'a'}}, {'track': {'id': 'old'}}, {'track': {'id': 'c'}}], 'next': None}
        assert c.replace_track_in_playlist('pl', 'old', track(9)) is True
        c.sp.playlist_remove_all_occurrences_of_items.assert_called_once_with('pl', ['old'])
        c.sp.playlist_add_items.assert_called_once_with(playlist_id='pl', items=['spotify:track:t9'], position=1)

    def test_replace_track_missing_is_noop(self):
        c = make_spotify()
        c._retry_api_call = lambda f, *a, **k: f(*a, **k)
        c.sp.playlist_items.return_value = {'items': [{'track': {'id': 'a'}}], 'next': None}
        assert c.replace_track_in_playlist('pl', 'old', track(9)) is False
        c.sp.playlist_add_items.assert_not_called()


# ------------------------------------------------------------- approval UI

def make_bot():
    from src.bot import JamBot
    with patch('src.bot.Database'), patch('src.bot.JambotCommands'), patch('src.bot.ChartCommands'), \
            patch.object(JamBot, 'cleanup_expired_workflows') as t:
        t.start = MagicMock()
        return JamBot()


class TestReviewUI:
    async def test_auto_pick_embed_shows_confidence_reason_and_alternatives(self):
        bot = make_bot()
        match = {'number': 1, 'title': 'Dark Hollow', 'stored_version': None,
                 'auto_pick': {**track(1, 'Dark Hollow'), 'confidence': 0.93, 'reason': 'Monroe original.'},
                 'spotify_results': [track(1, 'Dark Hollow'), track(2, 'Dark Hollow', 'Cover Band')]}
        e = await bot.create_song_approval_embed(match)
        assert 'Auto-picked' in e.description and '93%' in e.description and 'Monroe original.' in e.description
        assert any('Alternative' in f.name for f in e.fields)

    async def test_unsure_song_marks_judge_best_guess_and_explains(self):
        bot = make_bot()
        match = {'number': 2, 'title': 'Blue Night', 'stored_version': None,
                 'suggestion': {**track(3), 'confidence': 0.5, 'reason': 'Several similar versions.'},
                 'spotify_results': [track(4, 'Blue Night'), track(3, 'Blue Night')]}
        e = await bot.create_song_approval_embed(match)
        assert "judge's best guess" in e.fields[1].name and "judge's best guess" not in e.fields[0].name
        assert 'Not sure enough' in e.footer.text and '50%' in e.footer.text

    async def test_judge_rejected_single_candidate_is_not_preselected(self):
        bot = make_bot()
        match = {'number': 1, 'title': 'X', 'stored_version': None, 'judge_rejected': True,
                 'suggestion': {'confidence': 0.1, 'reason': 'Wrong song.'}, 'spotify_results': [track(1)]}
        e = await bot.create_song_approval_embed(match)
        assert 'None of these looked like the right song' in e.footer.text

    async def test_dm_preselects_auto_picks_and_counts_pending(self):
        bot = make_bot()
        sent = []

        def msg():
            m = MagicMock()
            m.id = len(sent) + 1000
            m.add_reaction = AsyncMock()
            sent.append(m)
            return m
        dm = MagicMock()
        dm.send = AsyncMock(side_effect=lambda *a, **k: msg())
        user = MagicMock()
        user.create_dm = AsyncMock(return_value=dm)
        bot.fetch_user = AsyncMock(return_value=user)
        ms = [
            {'number': 1, 'title': 'A', 'stored_version': None, 'spotify_results': [track(1), track(2)],
             'auto_pick': {**track(1), 'confidence': 0.9, 'reason': 'r'}},
            {'number': 2, 'title': 'B', 'stored_version': None, 'spotify_results': [track(3), track(4)]},
        ]
        await bot._send_approval_workflow_to_user(5, {'time': '6:30', 'date': '12/08/26'}, ms, 7, 42)
        wf = next(iter(bot.active_workflows.values()))
        assert wf['selections']['1']['selection_source'] == 'auto'
        assert '2' not in wf['selections'] and 2 not in wf['selections']
        summary_text = dm.send.call_args_list[-1].args[0]
        assert '1 song(s) were picked automatically and 1 need your decision' in summary_text


# --------------------------------------------------------------------- eval

def scripted_picker(choose):
    """choose(title) -> (candidate number, confidence)."""
    def handler(request):
        body = json.loads(request.content)
        title = json.loads(body["messages"][1]["content"])["requested_song"]
        n, conf = choose(title)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(
            {"pick": n, "confidence": conf, "reason": "scripted"})}}]})
    transport = httpx.MockTransport(handler)
    return SongPicker(api_key="k", model="m", timeout=5, client_factory=lambda: httpx.AsyncClient(transport=transport))


class TestEval:
    ENTRIES = [
        {'title': 'Dark Hollow', 'approved': track(1, 'Dark Hollow'), 'candidates': [track(1, 'Dark Hollow'), track(2, 'Dark Hollow', 'Cover')]},
        {'title': 'Blue Night', 'approved': track(3, 'Blue Night'), 'candidates': [track(4, 'Blue Night', 'Cover'), track(3, 'Blue Night')]},
        {'title': 'Rocky Top', 'approved': track(5, 'Rocky Top'), 'candidates': [track(6, 'Rocky Top', 'Cover'), track(7, 'Rocky Top', 'Other')]},  # approved not retrievable
        {'title': 'Farther Along', 'approved': track(8, 'Farther Along'), 'candidates': [track(8, 'Farther Along')]},
    ]

    async def test_agreement_coverage_and_precision(self):
        # right on Dark Hollow & Farther Along (confident); wrong-but-unsure on Blue Night; wrong on Rocky Top (retrieval miss)
        picks = {'Dark Hollow': (1, 0.95), 'Blue Night': (1, 0.6), 'Rocky Top': (1, 0.9), 'Farther Along': (1, 0.99)}
        report = await evaluate(self.ENTRIES, scripted_picker(lambda t: picks[t]))
        assert report.total == 4
        assert report.agreement == 0.5                        # 2 of 4
        assert report.retrieval_recall == 0.75
        assert round(report.agreement_when_retrievable, 3) == 0.667
        at = report.at_threshold(0.85)
        assert at['auto_approved'] == 3 and at['wrong_auto_picks'] == 1
        assert round(at['precision'], 3) == 0.667 and at['coverage'] == 0.75
        strict = report.at_threshold(0.97)
        assert strict['auto_approved'] == 1 and strict['precision'] == 1.0
        assert [r.title for r in report.disagreements()] == ['Blue Night', 'Rocky Top']
        assert 'Judge agrees with admin' in report.summary()

    async def test_leave_one_out_examples(self):
        seen = []

        def handler(request):
            body = json.loads(request.content)
            user = json.loads(body["messages"][1]["content"])
            seen.append((user['requested_song'], [e['song'] for e in user['approved_examples']]))
            return httpx.Response(200, json={"choices": [{"message": {"content": '{"pick":1,"confidence":0.9,"reason":"x"}'}}]})
        transport = httpx.MockTransport(handler)
        picker = SongPicker(api_key="k", model="m", timeout=5, client_factory=lambda: httpx.AsyncClient(transport=transport))
        await evaluate(self.ENTRIES, picker)
        for title, examples in seen:
            assert title not in examples and len(examples) == 3
