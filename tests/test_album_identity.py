"""Tests for one-album-one-identity resolution.

These cover the concrete failure that motivated the module: an album
whose tracks carry guest credits used to end up split across several
albums in a media server, because the album artist was derived per
track ("Various Artists" as soon as a track had two credits) and the
album title/date came from whichever YouTube Music entry matched that
one track.

Everything here is offline: MusicBrainz lookups are monkeypatched, so
the tests assert the grouping and consensus logic, not the network.
"""

from __future__ import annotations

import pytest

from downtify import album as album_mod
from downtify import downloader as dl
from downtify import providers
from downtify.musicbrainz import ReleaseIdentity


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No test in this file is allowed to reach MusicBrainz."""

    monkeypatch.setattr(
        album_mod.musicbrainz,
        'lookup_release',
        lambda *a, **k: pytest.fail('MusicBrainz must not be called'),
    )


def _track(name, artists, album='Sorry For Party Rocking', **extra):
    row = {
        'name': name,
        'artists': artists,
        'artist': ', '.join(artists),
        'album_name': album,
        'song_id': name,
    }
    row.update(extra)
    return row


# ── the album-artist fallback ──────────────────────────────────────
def test_guest_credit_no_longer_becomes_various_artists():
    """A featured guest is a track credit, never an album one."""

    assert dl._album_artist_for_tags(['LMFAO', 'Busta Rhymes']) == 'LMFAO'
    assert dl._album_artist_for_tags(['LMFAO, GoonRock']) == 'LMFAO'
    assert dl._album_artist_for_tags(['LMFAO & Calvin Harris']) == 'LMFAO'


def test_album_artist_fallback_handles_empty_credits():
    assert dl._album_artist_for_tags([]) is None


# ── grouping ───────────────────────────────────────────────────────
def test_editions_of_one_release_group_together():
    assert (
        album_mod.base_album_title('Sorry For Party Rocking (Deluxe Version)')
        == 'Sorry For Party Rocking'
    )
    assert (
        album_mod.base_album_title('Party Rock - Remastered') == 'Party Rock'
    )
    assert album_mod.base_album_title('Party Rock') == 'Party Rock'


def test_group_key_prefers_the_spotify_album_id():
    a = _track('A', ['LMFAO'], album='Whatever', spotify_album_id='abc')
    b = _track('B', ['Someone Else'], album='Other', spotify_album_id='abc')
    assert album_mod.group_key(a) == album_mod.group_key(b)


def test_editions_share_a_group_key():
    plain = _track('A', ['LMFAO'], album='Sorry For Party Rocking')
    deluxe = _track(
        'B', ['LMFAO'], album='Sorry For Party Rocking (Deluxe Version)'
    )
    assert album_mod.group_key(plain) == album_mod.group_key(deluxe)


# ── the regression this all exists for ─────────────────────────────
def test_guest_tracks_keep_the_album_artist_of_their_album():
    """The exact shape that split one LMFAO album into three."""

    songs = [
        _track('Sorry For Party Rocking', ['LMFAO']),
        _track('Take It To The Hole', ['LMFAO', 'Busta Rhymes']),
        _track('Reminds Me Of You', ['LMFAO', 'Calvin Harris']),
        _track(
            'Hot Dog',
            ['LMFAO'],
            album='Sorry For Party Rocking (Deluxe Version)',
        ),
    ]
    stamped, identities = album_mod.canonicalize(songs, use_musicbrainz=False)

    assert len(identities) == 1, 'one album must stay one album'
    assert {s['album_artist'] for s in stamped} == {'LMFAO'}
    assert len({s['album_name'] for s in stamped}) == 1


def test_real_compilation_still_becomes_various_artists():
    """Tracks Spotify says share one album, but with different leads."""

    songs = [
        _track('One', ['Artist A'], album='Now', spotify_album_id='c1'),
        _track('Two', ['Artist B'], album='Now', spotify_album_id='c1'),
        _track('Three', ['Artist C'], album='Now', spotify_album_id='c1'),
        _track('Four', ['Artist D'], album='Now', spotify_album_id='c1'),
    ]
    _, identities = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert next(iter(identities.values())).album_artist == 'Various Artists'


def test_the_most_precise_release_date_wins_when_none_is_commoner():
    songs = [
        _track('A', ['LMFAO'], release_date='2011'),
        _track('B', ['LMFAO'], release_date='2011-06-21'),
        _track('C', ['LMFAO'], release_date=''),
    ]
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['release_date'] for s in stamped} == {'2011-06-21'}
    assert {s['year'] for s in stamped} == {'2011'}


def test_one_reissue_does_not_restamp_the_whole_album():
    """The Bunbury "Flamingos" shape: fourteen files agree on a date and
    one anniversary pressing carries another. The fourteen win."""

    songs = [
        _track(f'T{i}', ['Bunbury'], album='Flamingos', release_date='2002')
        for i in range(14)
    ]
    songs.append(
        _track(
            'Reissue',
            ['Bunbury'],
            album='Flamingos',
            release_date='2022-11-04',
        )
    )
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['release_date'] for s in stamped} == {'2002'}


def test_track_total_is_shared_across_the_album():
    songs = [
        _track('A', ['LMFAO'], album_track_total=14),
        _track('B', ['LMFAO'], album_track_total=16),
    ]
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['album_track_total'] for s in stamped} == {16}


def test_a_compilation_already_tagged_va_is_not_split_again():
    """Retag path: the files' own album-artist tag holds them together."""

    songs = [
        _track(
            'One', ['Artist A'], album='Now', album_artist='Various Artists'
        ),
        _track(
            'Two', ['Artist B'], album='Now', album_artist='Various Artists'
        ),
        _track(
            'Three', ['Artist C'], album='Now', album_artist='Various Artists'
        ),
    ]
    _, identities = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert len(identities) == 1
    assert next(iter(identities.values())).album_artist == 'Various Artists'


# ── MusicBrainz overlay ────────────────────────────────────────────
def test_musicbrainz_supplies_the_canonical_title_and_mbids(monkeypatch):
    release = ReleaseIdentity(
        release_mbid='rel-1',
        release_group_mbid='rg-1',
        artist_mbid='art-1',
        title='Sorry for Party Rocking',
        artist_credit='LMFAO',
        date='2011-06-21',
        track_total=16,
        recording_mbids={'take it to the hole': 'rec-1'},
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    songs = [
        _track('Take It To The Hole', ['LMFAO', 'Busta Rhymes']),
        _track('Hot Dog', ['LMFAO']),
    ]
    stamped, _ = album_mod.canonicalize(songs)

    assert {s['album_name'] for s in stamped} == {'Sorry for Party Rocking'}
    assert {s['mb_album_id'] for s in stamped} == {'rel-1'}
    assert {s['mb_release_group_id'] for s in stamped} == {'rg-1'}
    assert stamped[0]['mb_track_id'] == 'rec-1'
    assert 'mb_track_id' not in stamped[1]


def test_a_greatest_hits_record_keeps_its_own_artist(monkeypatch):
    """A compilation is not the same thing as "Various Artists".

    Found against the real library: a Good Charlotte remix record is
    flagged as a compilation in MusicBrainz (secondary type) while being
    credited to Good Charlotte. Treating the two as one would recredit
    every greatest-hits album in a library to Various Artists.
    """

    release = ReleaseIdentity(
        release_mbid='rel-2',
        title='Greatest Remixes',
        artist_credit='Good Charlotte',
        is_compilation=True,
        is_various_artists=False,
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    stamped, _ = album_mod.canonicalize([_track('A', ['Good Charlotte'])])
    assert stamped[0]['album_artist'] == 'Good Charlotte'
    assert stamped[0]['mb_album_id'] == 'rel-2'


def test_a_lone_track_is_not_recredited_to_various_artists(monkeypatch):
    """The credibility guard outranks a Various Artists credit.

    One track whose own tags name a single artist is too little evidence
    to accept a release credited to somebody else, however the release
    is classified. The legitimate Various Artists path needs local
    evidence of several lead artists - see the compilation test above.
    """

    release = ReleaseIdentity(
        release_mbid='rel-3',
        title='A Real Compilation',
        artist_credit='Various Artists',
        is_compilation=True,
        is_various_artists=True,
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    stamped, _ = album_mod.canonicalize([_track('A', ['Some Artist'])])
    assert stamped[0]['album_artist'] == 'Some Artist'
    assert 'mb_album_id' not in stamped[0]


# ── the enrichment lock ────────────────────────────────────────────
def test_locked_albums_survive_a_contradicting_youtube_match():
    """A per-track YT Music hit must not move a track to another album.

    This is the bug that put a Party Rock track on Sorry For Party
    Rocking as track 15/16.
    """

    song = {
        'name': "I'm In Miami Bitch",
        'artists': ['LMFAO'],
        'album_name': 'Party Rock',
        'album_artist': 'LMFAO',
        'release_date': '2009-06-30',
        'track_number': 1,
        'album_track_total': 14,
        'album_locked': True,
    }
    match = {
        'album': {'name': 'Sorry For Party Rocking'},
        'year': '2011',
        'thumbnails': [{'url': 'https://example.invalid/cover.jpg'}],
    }
    enriched = providers.enrich_from_match(song, match)

    assert enriched['album_name'] == 'Party Rock'
    assert enriched['release_date'] == '2009-06-30'
    assert enriched['album_track_total'] == 14
    # track-level gaps may still be filled
    assert enriched['cover_url'] == 'https://example.invalid/cover.jpg'


def test_a_contradicting_release_does_not_hijack_the_album_artist(
    monkeypatch,
):
    """A title collision must not overturn a tag the files agree on.

    Found against the real library: a single loose Good Charlotte track
    matched a "Greatest Remixes" compilation in MusicBrainz and would
    have been recredited to Various Artists.
    """

    release = ReleaseIdentity(
        release_mbid='rel-x',
        title='Greatest Remixes',
        artist_credit='Various Artists',
        is_compilation=True,
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    songs = [
        _track('Some Track', ['Good Charlotte'], album='Greatest Remixes')
    ]
    stamped, identities = album_mod.canonicalize(songs)

    assert stamped[0]['album_artist'] == 'Good Charlotte'
    assert 'mb_album_id' not in stamped[0]
    assert not next(iter(identities.values())).resolved_by_musicbrainz


def test_a_matching_credit_is_still_accepted(monkeypatch):
    release = ReleaseIdentity(
        release_mbid='rel-y',
        title='Parachutes',
        artist_credit='Coldplay',
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    stamped, _ = album_mod.canonicalize([
        _track('Yellow', ['Coldplay'], album='Parachutes')
    ])
    assert stamped[0]['mb_album_id'] == 'rel-y'


def test_a_genuine_multi_artist_group_still_accepts_a_compilation(
    monkeypatch,
):
    release = ReleaseIdentity(
        release_mbid='rel-z',
        title='Now',
        artist_credit='Various Artists',
        is_compilation=True,
        is_various_artists=True,
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    songs = [
        _track('One', ['Artist A'], album='Now', spotify_album_id='c9'),
        _track('Two', ['Artist B'], album='Now', spotify_album_id='c9'),
    ]
    stamped, _ = album_mod.canonicalize(songs)
    assert stamped[0]['album_artist'] == 'Various Artists'
    assert stamped[0]['mb_album_id'] == 'rel-z'


def test_a_track_missing_the_original_date_inherits_the_albums(monkeypatch):
    """The DLD "Primario" shape: 14 files tagged by an earlier tool, one
    added later by Downtify with no original date and no MBID.

    Navidrome takes an album's date from the original release date when
    present, so the odd file out became a second album of its own.
    """

    release = ReleaseIdentity(
        release_mbid='rel-p',
        title='Primario',
        artist_credit='DLD',
        date='2013-08-06',
        original_date='2012-09-18',
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    songs = [
        _track(
            'Viejo',
            ['DLD'],
            album='Primario',
            original_date='2012-09-18',
            mb_album_id='rel-p',
        ),
        _track('Agregado Despues', ['DLD'], album='Primario'),
    ]
    stamped, identities = album_mod.canonicalize(songs)

    assert len(identities) == 1
    assert {s['original_date'] for s in stamped} == {'2012-09-18'}
    assert {s['mb_album_id'] for s in stamped} == {'rel-p'}


def test_conflicting_album_mbids_are_unified(monkeypatch):
    """The Elephunk shape: same album, same artist, two different MBIDs.

    Navidrome groups on the release id, so ten tracks with one id and
    one with another showed up as two albums. What matters is that the
    album comes out with a single id - which one is secondary.
    """

    monkeypatch.setattr(
        album_mod.musicbrainz,
        'lookup_release',
        lambda *a, **k: ReleaseIdentity(
            release_mbid='rel-e',
            title='Elephunk',
            artist_credit='The Black Eyed Peas',
        ),
    )
    songs = [
        _track(
            'A',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
        ),
        _track(
            'B',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
        ),
        _track(
            'C',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='eae65e18',
        ),
    ]
    stamped, identities = album_mod.canonicalize(songs)

    assert len(identities) == 1
    assert len({s['mb_album_id'] for s in stamped}) == 1


def test_the_original_date_survives_without_musicbrainz():
    """Offline, the album's own consensus still unifies the odd file."""

    songs = [
        _track('A', ['DLD'], album='Primario', original_date='2012-09-18'),
        _track('B', ['DLD'], album='Primario'),
    ]
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['original_date'] for s in stamped} == {'2012-09-18'}


def test_conflicting_mbids_are_unified_without_musicbrainz():
    """The Elephunk shape again, but with MusicBrainz unavailable.

    When the lookup fails - rate limited, offline, no match - the album
    must still end up with one identity. Leaving the files' own
    conflicting ids untouched would leave the album split, which is the
    whole problem.
    """

    songs = [
        _track(
            'A',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
        ),
        _track(
            'B',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
        ),
        _track(
            'C',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='eae65e18',
        ),
    ]
    stamped, identities = album_mod.canonicalize(songs, use_musicbrainz=False)

    assert len(identities) == 1
    assert {s['mb_album_id'] for s in stamped} == {'1369fdd5'}


def test_musicbrainz_supplies_ids_when_the_files_have_none(monkeypatch):
    """The freshly-downloaded case: nothing on disk to preserve."""

    release = ReleaseIdentity(
        release_mbid='rel-fresh',
        release_group_mbid='rg-fresh',
        title='Elephunk',
        artist_credit='The Black Eyed Peas',
    )
    monkeypatch.setattr(
        album_mod.musicbrainz, 'lookup_release', lambda *a, **k: release
    )
    stamped, _ = album_mod.canonicalize([
        _track('A', ['The Black Eyed Peas'], album='Elephunk')
    ])
    assert stamped[0]['mb_album_id'] == 'rel-fresh'
    assert stamped[0]['mb_release_group_id'] == 'rg-fresh'


def test_an_existing_release_id_is_preferred_over_a_fresh_search(
    monkeypatch,
):
    """Curation already on disk beats a new lookup.

    Several editions of a record score identically in MusicBrainz, so
    the winner varies between runs; rewriting a majority id the files
    already agree on would churn the library on every pass and undo
    whatever tagged it first.
    """

    monkeypatch.setattr(
        album_mod.musicbrainz,
        'lookup_release',
        lambda *a, **k: pytest.fail('must not search when ids exist'),
    )
    songs = [
        _track(
            'A',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
            original_date='2003-06-24',
        ),
        _track(
            'B',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='1369fdd5',
            original_date='2003-06-24',
        ),
        _track(
            'C',
            ['The Black Eyed Peas'],
            album='Elephunk',
            mb_album_id='eae65e18',
        ),
    ]
    stamped, _ = album_mod.canonicalize(songs)

    assert {s['mb_album_id'] for s in stamped} == {'1369fdd5'}
    assert {s['original_date'] for s in stamped} == {'2003-06-24'}


def test_an_outlier_edition_does_not_rewrite_the_albums_track_total():
    """One file from a 17-track edition must not relabel ten 16-track
    album-mates, which is churn for no gain."""

    songs = [
        _track(f'T{i}', ['BEP'], album='Elephunk', album_track_total=16)
        for i in range(10)
    ]
    songs.append(
        _track('Odd', ['BEP'], album='Elephunk', album_track_total=17)
    )
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['album_track_total'] for s in stamped} == {16}


def test_a_tied_track_total_prefers_the_fuller_tracklist():
    songs = [
        _track('A', ['X'], album='Alb', album_track_total=12),
        _track('B', ['X'], album='Alb', album_track_total=14),
    ]
    stamped, _ = album_mod.canonicalize(songs, use_musicbrainz=False)
    assert {s['album_track_total'] for s in stamped} == {14}
