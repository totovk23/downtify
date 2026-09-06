"""Provider selection in :mod:`downtify.lyrics`.

lrclib holds several records per recording, and the exact ``/api/get``
lookup returns only one of them - often the plain-text copy of a track
that is also stored synced under a different release. These tests pin
down that timestamps win whenever they exist.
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


class _Response:
    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise AssertionError('unexpected error status')


@pytest.fixture
def routes(monkeypatch):
    """Map an lrclib endpoint name onto the payload it answers with."""

    table: dict[str, Any] = {}

    def fake_get(url, params=None, headers=None, timeout=None):
        endpoint = url.rsplit('/', 1)[-1]
        payload = table[endpoint]
        if payload is None:
            return _Response(None, status_code=404)
        return _Response(payload)

    monkeypatch.setattr(lyrics_mod.requests, 'get', fake_get)
    return table


def test_a_plain_only_exact_hit_still_looks_for_timestamps(routes):
    routes['get'] = {'plainLyrics': 'texto exacto', 'syncedLyrics': ''}
    routes['search'] = [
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
    routes['get'] = {
        'plainLyrics': 'texto',
        'syncedLyrics': '[00:01.00] texto',
    }
    routes['search'] = KeyError  # touching it would raise

    found = lyrics_mod.fetch(SONG, ['lrclib'])

    assert found is not None
    assert found.synced == '[00:01.00] texto'


def test_plain_survives_when_search_has_no_timestamps_either(routes):
    routes['get'] = {'plainLyrics': 'texto exacto', 'syncedLyrics': ''}
    routes['search'] = [
        {'duration': 175, 'plainLyrics': 'texto', 'syncedLyrics': ''}
    ]

    found = lyrics_mod.fetch(SONG, ['lrclib'])

    assert found is not None
    assert found.synced is None
    assert found.plain == 'texto exacto'


def test_search_takes_the_synced_take_over_the_closer_plain_one(routes):
    routes['get'] = None
    routes['search'] = [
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

    routes['get'] = None
    routes['search'] = [
        {'duration': 175, 'plainLyrics': 'texto', 'syncedLyrics': ''},
        {
            'duration': 255,
            'plainLyrics': 'texto',
            'syncedLyrics': '[00:19.10] x',
        },
    ]

    found = lyrics_mod._search_lrclib(SONG)

    assert found is not None
    assert found.synced is None
    assert found.plain == 'texto'


def test_every_take_is_too_far_off(routes):
    routes['get'] = None
    routes['search'] = [
        {
            'duration': 255,
            'plainLyrics': 'texto',
            'syncedLyrics': '[00:19.10] x',
        }
    ]

    assert lyrics_mod._search_lrclib(SONG) is None


def test_an_unknown_track_yields_nothing(routes):
    routes['get'] = None
    routes['search'] = []

    assert lyrics_mod.fetch(SONG, ['lrclib']) is None
