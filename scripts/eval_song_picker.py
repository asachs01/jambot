#!/usr/bin/env python3
"""Measure how often the song judge agrees with what admins approved.

Usage:
  # 1) Build a fixture from the production songs table (read-only) + Spotify search
  DATABASE_URL=... SPOTIFY_CLIENT_ID=... SPOTIFY_CLIENT_SECRET=... \\
      python scripts/eval_song_picker.py --guild 1373334202199838912 --export eval_fixture.json

  # 2) Score the judge against that fixture (needs OPENROUTER_API_KEY)
  OPENROUTER_API_KEY=... python scripts/eval_song_picker.py --fixture eval_fixture.json

Step 1 only SELECTs from the database (read-only session) and uses Spotify's
client-credentials flow, so it never touches your Spotify user tokens. Songs the
bot picked automatically (selection_source = 'auto') are excluded: only human
approvals are ground truth. Re-run step 2 as often as you like to compare models or
prompts without calling Spotify again.

Options: --model, --threshold, --limit, --out report.json
"""
import argparse
import asyncio
import base64
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import httpx  # noqa: E402

from src.song_picker import SongPicker  # noqa: E402
from src.song_picker_eval import evaluate, load_entries  # noqa: E402
from src.song_titles import strip_key_suffix  # noqa: E402


def _spotify_app_token() -> str:
    cid, secret = os.environ['SPOTIFY_CLIENT_ID'], os.environ['SPOTIFY_CLIENT_SECRET']
    basic = base64.b64encode(f"{cid}:{secret}".encode()).decode()
    r = httpx.post(
        'https://accounts.spotify.com/api/token',
        data={'grant_type': 'client_credentials'},
        headers={'Authorization': f'Basic {basic}'}, timeout=15,
    )
    r.raise_for_status()
    return r.json()['access_token']


def _search(token: str, query: str, limit: int = 10):
    r = httpx.get(
        'https://api.spotify.com/v1/search',
        params={'q': query, 'type': 'track', 'limit': limit},
        headers={'Authorization': f'Bearer {token}'}, timeout=15,
    )
    r.raise_for_status()
    out = []
    for it in r.json().get('tracks', {}).get('items', []):
        album = it.get('album') or {}
        out.append({
            'id': it['id'], 'name': it['name'],
            'artist': ', '.join(a['name'] for a in it['artists']),
            'album': album.get('name') or 'Unknown Album',
            'url': it['external_urls']['spotify'], 'uri': it['uri'],
            'duration_ms': it.get('duration_ms'), 'popularity': it.get('popularity'),
            'release_date': album.get('release_date'), 'album_type': album.get('album_type'),
        })
    return out


def build_fixture(guild_id: int, limit: int, per_song: int):
    import psycopg2
    conn = psycopg2.connect(os.environ['DATABASE_URL'], options='-c default_transaction_read_only=on')
    conn.set_session(readonly=True, autocommit=True)
    cur = conn.cursor()
    cur.execute(
        """SELECT song_title, spotify_track_id, spotify_track_name, artist, album
           FROM songs WHERE guild_id = %s AND COALESCE(selection_source, 'admin') <> 'auto'
           ORDER BY last_used DESC LIMIT %s""",
        (guild_id, limit),
    )
    rows = cur.fetchall()
    conn.close()

    token = _spotify_app_token()
    entries = []
    for title, tid, tname, artist, album in rows:
        clean = strip_key_suffix(title)
        seen, pool = set(), []
        for q in (f'track:"{clean}"', clean):
            for t in _search(token, q, per_song):
                if t['id'] not in seen:
                    seen.add(t['id'])
                    pool.append(t)
        entries.append({
            'title': clean,
            'approved': {'id': tid, 'name': tname, 'artist': artist, 'album': album},
            'candidates': pool[:per_song],
        })
        print(f"  {clean}: {len(pool)} candidates", file=sys.stderr)
    return entries


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--fixture', help='JSON fixture to score')
    ap.add_argument('--export', help='Write a fixture built from the DB to this path')
    ap.add_argument('--guild', type=int, help='Guild id (for --export)')
    ap.add_argument('--limit', type=int, default=200, help='Max songs')
    ap.add_argument('--per-song', type=int, default=8, help='Candidates per song')
    ap.add_argument('--model', default=None)
    ap.add_argument('--threshold', type=float, default=0.85)
    ap.add_argument('--out', help='Write the full per-song report to this JSON path')
    args = ap.parse_args()

    if args.export:
        if not args.guild:
            ap.error('--export needs --guild')
        entries = build_fixture(args.guild, args.limit, args.per_song)
        with open(args.export, 'w', encoding='utf-8') as f:
            json.dump(entries, f, indent=2)
        print(f'Wrote {len(entries)} entries to {args.export}')
        return

    if not args.fixture:
        ap.error('give --fixture (or --export to build one)')
    entries = load_entries(args.fixture)[:args.limit]
    picker = SongPicker(model=args.model)
    if not picker.available:
        sys.exit('OPENROUTER_API_KEY is not set')
    report = await evaluate(entries, picker, threshold=args.threshold)
    print(report.summary())
    print('\nDisagreements:')
    for r in report.disagreements():
        print(f"- {r.title}: judge={r.picked_label} ({r.confidence:.2f}) admin={r.approved_label} :: {r.reason}")
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as f:
            json.dump([r.__dict__ for r in report.rows], f, indent=2)


if __name__ == '__main__':
    asyncio.run(main())
