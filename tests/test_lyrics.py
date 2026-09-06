"""Provider selection in :mod:`downtify.lyrics`.

Timestamps are the scarce half of a lyric, and no single service has
them for everything: lrclib holds several records per recording and the
exact lookup returns only one, while NetEase and QQ answer a fuzzy
search that needs sifting. These tests pin down that a synced result
always beats a plain one, whichever provider it came from.
"""

from __future__ import annotations

from typing import Any

import pytest

from downtify import lyrics as lyrics_mod

SONG = {
    'name': 'Le repas',
    'artists': ['Da Silva'],
    'album_name': 'La Distance',
    'duration': 175,
}

# Endpoint markers, matched against the request URL.
LRCLIB_GET = 'lrclib.net/api/get'
LRCLIB_SEARCH = 'lrclib.net/api/search'
NETEASE_SEARCH = 'cloudsearch'
NETEASE_LYRIC = 'song/lyric'
QQ_SEARCH = 'search_for_qq_cp'
QQ_LYRIC = 'fcg_query_lyric_new'


class _Response:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError('no json')
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise lyrics_mod.requests.RequestException('boom')


@pytest.fixture
def routes(monkeypatch):
    """Map an endpoint marker onto the payload it answers with.

    A marker left out of the table is one the test says must never be
    reached, so hitting it fails loudly instead of silently passing.
    """

    table: dict[str, Any] = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        for marker, payload in table.items():
            if marker in url:
                if payload is None:
                    return _Response(None, status_code=404)
                return _Response(payload)
        raise AssertionError(f'unexpected request to {url}')

    monkeypatch.setattr(lyrics_mod.requests, 'get', fake_get)
    return table


def _netease_hit(song_id='1', duration_ms=175000, artist='Da Silva'):
    return {'id': song_id, 'dt': duration_ms, 'ar': [{'name': artist}]}


def _qq_hit(mid='m1', interval=175, artist='Da Silva'):
    return {'songmid': mid, 'interval': interval, 'singer': [{'name': artist}]}


# ── lrclib ───────────────────────────────────────────────────────────


def test_a_plain_only_exact_hit_still_looks_for_timestamps(routes):
    routes[LRCLIB_GET] = {'plainLyrics': 'texto exacto', 'syncedLyrics': ''}
    routes[LRCLIB_SEARCH] = [
        {
            'duration': 175,
            'plainLyrics': 'otro texto',
            'syncedLyrics': '[00:19.10] texto',
        }
    ]

    found = lyrics_mod.fetch(SONG, ['lrclib'])

    assert found is not None
    assert found.synced == '[00:19.10] texto'
    # The exact lookup matched title, artist, album and duration at once,
    # so its plain text is the more trustworthy of the two.
    assert found.plain == 'texto exacto'


def test_a_synced_exact_hit_never_asks_search(routes):
    routes[LRCLIB_GET] = {
        'plainLyrics': 'texto',
        'syncedLyrics': '[00:01.00] texto',
    }

    found = lyrics_mod.fetch(SONG, ['lrclib'])

    assert found is not None
    assert found.synced == '[00:01.00] texto'


def test_plain_survives_when_search_has_no_timestamps_either(routes):
    routes[LRCLIB_GET] = {'plainLyrics': 'texto exacto', 'syncedLyrics': ''}
    routes[LRCLIB_SEARCH] = [
        {'duration': 175, 'plainLyrics': 'texto', 'syncedLyrics': ''}
    ]

    found = lyrics_mod.fetch(SONG, ['lrclib'])

    assert found is not None
    assert found.synced is None
    assert found.plain == 'texto exacto'


def test_search_takes_the_synced_take_over_the_closer_plain_one(routes):
    routes[LRCLIB_GET] = None
    routes[LRCLIB_SEARCH] = [
        {'duration': 175, 'plainLyrics': 'texto', 'syncedLyrics': ''},
        {
            'duration': 177,
            'plainLyrics': 'texto',
            'syncedLyrics': '[00:19.10] texto',
        },
    ]

    found = lyrics_mod._search_lrclib(SONG)

    assert found is not None
    assert found.synced == '[00:19.10] texto'


def test_a_synced_take_too_far_off_in_duration_is_still_rejected(routes):
    """A live cut is a different recording, timestamps and all."""

    routes[LRCLIB_GET] = None
    routes[LRCLIB_SEARCH] = [
        {'duration': 175, 'plainLyrics': 'texto', 'syncedLyrics': ''},
        {'duration': 255, 'plainLyrics': 'x', 'syncedLyrics': '[00:19.10] x'},
    ]

    found = lyrics_mod._search_lrclib(SONG)

    assert found is not None
    assert found.synced is None
    assert found.plain == 'texto'


def test_every_lrclib_take_is_too_far_off(routes):
    routes[LRCLIB_GET] = None
    routes[LRCLIB_SEARCH] = [
        {'duration': 255, 'plainLyrics': 'x', 'syncedLyrics': '[00:19.10] x'}
    ]

    assert lyrics_mod._search_lrclib(SONG) is None


# ── Combining providers ──────────────────────────────────────────────


def test_a_plain_hit_does_not_stop_the_next_provider(routes):
    """The whole point of running two at once."""

    routes[LRCLIB_GET] = {'plainLyrics': 'texto lrclib', 'syncedLyrics': ''}
    routes[LRCLIB_SEARCH] = []
    routes[NETEASE_SEARCH] = {'result': {'songs': [_netease_hit()]}}
    routes[NETEASE_LYRIC] = {'lrc': {'lyric': '[00:19.10]texto netease'}}

    found = lyrics_mod.fetch(SONG, ['lrclib', 'netease'])

    assert found is not None
    assert found.synced == '[00:19.10]texto netease'
    # Plain text stays with the provider the user ranked first.
    assert found.plain == 'texto lrclib'


def test_a_synced_hit_stops_the_providers_after_it(routes):
    routes[LRCLIB_GET] = {
        'plainLyrics': 'texto',
        'syncedLyrics': '[00:01.00] texto',
    }

    found = lyrics_mod.fetch(SONG, ['lrclib', 'netease', 'qqmusic'])

    assert found is not None
    assert found.synced == '[00:01.00] texto'


def test_the_last_provider_supplies_the_timestamps(routes):
    routes[LRCLIB_GET] = None
    routes[LRCLIB_SEARCH] = []
    routes[NETEASE_SEARCH] = {'result': {'songs': []}}
    routes[QQ_SEARCH] = {'data': {'song': {'list': [_qq_hit()]}}}
    routes[QQ_LYRIC] = {'code': 0, 'lyric': '[00:19.10]texto qq'}

    found = lyrics_mod.fetch(SONG, ['lrclib', 'netease', 'qqmusic'])

    assert found is not None
    assert found.synced == '[00:19.10]texto qq'


def test_an_unknown_provider_is_skipped_not_fatal(routes):
    routes[LRCLIB_GET] = {
        'plainLyrics': 'texto',
        'syncedLyrics': '[00:01.00] texto',
    }

    found = lyrics_mod.fetch(SONG, ['genius', 'lrclib'])

    assert found is not None
    assert found.synced == '[00:01.00] texto'


def test_a_provider_that_blows_up_does_not_sink_the_rest(routes, monkeypatch):
    monkeypatch.setitem(
        lyrics_mod._PROVIDER_FNS,
        'netease',
        lambda song: (_ for _ in ()).throw(RuntimeError('boom')),
    )
    routes[QQ_SEARCH] = {'data': {'song': {'list': [_qq_hit()]}}}
    routes[QQ_LYRIC] = {'code': 0, 'lyric': '[00:19.10]texto qq'}

    found = lyrics_mod.fetch(SONG, ['netease', 'qqmusic'])

    assert found is not None
    assert found.synced == '[00:19.10]texto qq'


def test_nobody_has_it(routes):
    routes[LRCLIB_GET] = None
    routes[LRCLIB_SEARCH] = []
    routes[NETEASE_SEARCH] = {'result': {'songs': []}}
    routes[QQ_SEARCH] = {'data': {'song': {'list': []}}}

    assert lyrics_mod.fetch(SONG, ['lrclib', 'netease', 'qqmusic']) is None


# ── NetEase and QQ candidate matching ────────────────────────────────


def test_a_search_hit_of_the_wrong_length_is_not_this_recording(routes):
    """Fuzzy search returns remixes and live cuts under the same title."""

    routes[NETEASE_SEARCH] = {
        'result': {'songs': [_netease_hit(duration_ms=120000)]}
    }

    assert lyrics_mod._netease(SONG) is None


def test_the_runner_up_gets_a_turn_when_the_best_hit_has_no_lyrics(
    routes, monkeypatch
):
    calls: list[str] = []

    def fake_lyric(song_id):
        calls.append(song_id)
        if song_id == 'a':
            return None
        return lyrics_mod.Lyrics(synced='[00:19.10]texto')

    routes[NETEASE_SEARCH] = {
        'result': {
            'songs': [
                _netease_hit(song_id='a', duration_ms=175000),
                _netease_hit(song_id='b', duration_ms=176000),
            ]
        }
    }
    monkeypatch.setattr(lyrics_mod, '_netease_lyric', fake_lyric)

    found = lyrics_mod._netease(SONG)

    assert calls == ['a', 'b']
    assert found is not None
    assert found.synced == '[00:19.10]texto'


def test_the_right_artist_wins_a_tie_on_duration(routes):
    routes[QQ_SEARCH] = {
        'data': {
            'song': {
                'list': [
                    _qq_hit(mid='cover', interval=175, artist='Otra Banda'),
                    _qq_hit(mid='real', interval=175, artist='Da Silva'),
                ]
            }
        }
    }
    routes[QQ_LYRIC] = {'code': 0, 'lyric': '[00:19.10]texto'}

    assert (
        lyrics_mod._rank(
            [
                lyrics_mod._Candidate('cover', 175, ['Otra Banda']),
                lyrics_mod._Candidate('real', 175, ['Da Silva']),
            ],
            SONG,
        )[0].ref
        == 'real'
    )


def test_a_different_name_for_the_same_artist_is_not_disqualifying(routes):
    """Jay Chou on one service, 周杰伦 on the other - duration decides."""

    ranked = lyrics_mod._rank(
        [lyrics_mod._Candidate('x', 175, ['周杰伦'])],
        {'name': 'x', 'artists': ['Jay Chou'], 'duration': 175},
    )

    assert [c.ref for c in ranked] == ['x']


def test_without_a_duration_the_artist_is_the_only_guard(routes):
    ranked = lyrics_mod._rank(
        [
            lyrics_mod._Candidate('mine', 0, ['Da Silva']),
            lyrics_mod._Candidate('theirs', 0, ['Otra Banda']),
        ],
        {'name': 'Le repas', 'artists': ['Da Silva']},
    )

    assert [c.ref for c in ranked] == ['mine']


def test_qq_reporting_no_lyrics_stored_is_a_miss_not_a_crash(routes):
    routes[QQ_SEARCH] = {'data': {'song': {'list': [_qq_hit()]}}}
    routes[QQ_LYRIC] = {'code': -1901, 'lyric': ''}

    assert lyrics_mod._qqmusic(SONG) is None


# ── LRC parsing ──────────────────────────────────────────────────────


def test_an_lrc_blob_yields_both_halves():
    found = lyrics_mod._split_lrc(
        '[ti:Le repas]\n[offset:0]\n[00:19.10]primera\n[00:25.00]segunda\n'
    )

    assert found is not None
    # The header tags would show up as a line of gibberish in a player.
    assert found.synced == '[00:19.10]primera\n[00:25.00]segunda'
    assert found.plain == 'primera\nsegunda'


def test_a_blob_without_timestamps_is_plain_text():
    found = lyrics_mod._split_lrc('primera\nsegunda')

    assert found is not None
    assert found.synced is None
    assert found.plain == 'primera\nsegunda'


def test_nothing_but_header_tags_is_nothing():
    assert lyrics_mod._split_lrc('[ti:Le repas]\n[offset:0]\n') is None
    assert lyrics_mod._split_lrc('') is None
