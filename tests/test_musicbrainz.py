"""Tests for the MusicBrainz release lookup.

Fully offline: every HTTP call is monkeypatched. The properties worth
pinning down are the ones that decide whether curated data is trusted —
above all that a rate-limited request is never mistaken for "this album
does not exist", since that answer would be cached forever.
"""

from __future__ import annotations

import pytest

from downtify import musicbrainz as mb


@pytest.fixture(autouse=True)
def _no_cache_no_sleep(monkeypatch):
    monkeypatch.setattr(mb, '_cache', lambda: None)
    monkeypatch.setattr(mb.time, 'sleep', lambda _s: None)
    monkeypatch.setattr(mb, '_throttle', lambda: None)


class _Response:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f'HTTP {self.status_code}')

    def json(self):
        return self._payload


def _release(title='Fallen', artist='Evanescence', tracks=12, date='2003'):
    return {
        'id': 'rel-1',
        'title': title,
        'date': date,
        'track-count': tracks,
        'artist-credit': [{'name': artist, 'artist': {'id': 'art-1'}}],
        'release-group': {'id': 'rg-1', 'primary-type': 'Album'},
    }


# ── the rate-limit trap ────────────────────────────────────────────
def test_rate_limited_lookup_is_not_a_missing_album(monkeypatch):
    """A 503 means "ask again", never "no such release"."""

    monkeypatch.setattr(mb.requests, 'get', lambda *a, **k: _Response(503))
    stored: list = []
    monkeypatch.setattr(
        mb, '_cache_put', lambda key, value: stored.append((key, value))
    )
    assert mb.lookup_release('Fallen', 'Evanescence', 12) is None
    assert stored == [], 'a rate-limited lookup must not be cached'


def test_rate_limit_is_retried_then_succeeds(monkeypatch):
    calls = {'n': 0}

    def fake_get(*_a, **_k):
        calls['n'] += 1
        if calls['n'] < 3:
            return _Response(503)
        return _Response(200, {'releases': [_release()]})

    monkeypatch.setattr(mb.requests, 'get', fake_get)
    monkeypatch.setattr(mb, '_fetch_release_detail', lambda _m: None)
    identity = mb.lookup_release('Fallen', 'Evanescence', 12)
    assert identity is not None
    assert identity.release_mbid == 'rel-1'
    assert calls['n'] == 3


def test_a_genuine_empty_result_is_cached_as_a_miss(monkeypatch):
    monkeypatch.setattr(
        mb.requests, 'get', lambda *a, **k: _Response(200, {'releases': []})
    )
    stored: list = []
    monkeypatch.setattr(
        mb, '_cache_put', lambda key, value: stored.append((key, value))
    )
    assert mb.lookup_release('Not An Album', 'Nobody', 0) is None
    assert stored
    assert stored[0][1] is None


# ── query shape ────────────────────────────────────────────────────
def test_edition_suffixes_are_stripped_before_searching(monkeypatch):
    """MusicBrainz has no release titled "... (Deluxe Version)"."""

    seen: list[str] = []

    def fake_get(_url, params=None, **_k):
        seen.append((params or {}).get('query', ''))
        return _Response(200, {'releases': []})

    monkeypatch.setattr(mb.requests, 'get', fake_get)
    mb.lookup_release('Sorry For Party Rocking (Deluxe Version)', 'LMFAO', 16)
    assert seen
    assert 'Deluxe' not in seen[0]
    assert 'Sorry For Party Rocking' in seen[0]


def test_track_count_is_dropped_on_a_second_attempt(monkeypatch):
    """Bonus tracks make the count the least reliable input we have."""

    seen: list[str] = []

    def fake_get(_url, params=None, **_k):
        query = (params or {}).get('query', '')
        seen.append(query)
        if 'tracks:' in query:
            return _Response(200, {'releases': []})
        return _Response(200, {'releases': [_release(tracks=14)]})

    monkeypatch.setattr(mb.requests, 'get', fake_get)
    monkeypatch.setattr(mb, '_fetch_release_detail', lambda _m: None)
    assert mb.lookup_release('Fallen', 'Evanescence', 12) is not None
    assert len(seen) == 2
    assert 'tracks:' in seen[0]
    assert 'tracks:' not in seen[1]


# ── scoring ────────────────────────────────────────────────────────
def test_a_weak_candidate_does_not_overwrite_spotify(monkeypatch):
    unrelated = _release(title='Something Else', artist='Another Band')
    monkeypatch.setattr(
        mb.requests,
        'get',
        lambda *a, **k: _Response(200, {'releases': [unrelated]}),
    )
    assert mb.lookup_release('Fallen', 'Evanescence', 12) is None


def test_various_artists_credit_is_detected():
    assert mb._is_various_artists(_release(artist='Various Artists'))


def test_a_single_artist_credit_is_not_various_artists():
    assert not mb._is_various_artists(_release(artist='LMFAO'))


def test_secondary_type_compilation_is_honoured():
    release = _release()
    release['release-group']['secondary-types'] = ['Compilation']
    assert mb._is_compilation(release)


def test_a_compilation_is_not_automatically_various_artists():
    """A greatest-hits record still belongs to its own artist."""

    release = _release(artist='Good Charlotte')
    release['release-group']['secondary-types'] = ['Compilation']
    assert mb._is_compilation(release)
    assert not mb._is_various_artists(release)


# ── AcoustID gating ────────────────────────────────────────────────
def test_acoustid_is_inactive_without_a_client_key(monkeypatch):
    monkeypatch.delenv('DOWNTIFY_ACOUSTID_KEY', raising=False)
    assert not mb.acoustid_enabled()


def test_fingerprint_lookup_is_a_no_op_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(mb, 'acoustid_enabled', lambda: False)
    monkeypatch.setattr(
        mb.requests,
        'post',
        lambda *a, **k: pytest.fail('AcoustID must not be called'),
    )
    assert mb.lookup_by_fingerprint(tmp_path / 'x.mp3') is None
